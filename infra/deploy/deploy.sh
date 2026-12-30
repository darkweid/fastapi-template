#!/usr/bin/env bash
# Deploy the stack on the target box. Run from anywhere inside the checkout.
#
# Modes:
#   BUILD=1 (default) - build the application image on the box. Bootstrap path:
#           works before any registry exists, and is what `make deploy-prod` uses.
#   BUILD=0 - pull APP_IMAGE, the image CI already built and pushed to GHCR.
#           The CD path: the box never compiles, so a broken build fails in CI
#           instead of halfway through a production deploy.
#
# Order matters: data services first, then migrations, then the application.
# A failed migration aborts the deploy with the previous app still serving. The
# app rolls without downtime: a new container starts beside the serving one and
# takes over only once healthy (roll_app below); one that never turns healthy is
# removed and the previous one keeps serving.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_ROOT"

# One deploy at a time, locked on the checkout directory itself. CD takes the same
# lock before it moves the checkout (.github/workflows/_deploy.yml) and passes the
# descriptor on: locking an inherited descriptor again succeeds, a new one would
# wait for its own parent.
if [ -z "${DEPLOY_LOCK_FD:-}" ]; then
  exec 9<"$REPO_ROOT"
  DEPLOY_LOCK_FD=9
fi
file_identity() { stat -L -c '%d:%i' "$1"; }
if [ "$(file_identity "/proc/self/fd/$DEPLOY_LOCK_FD" 2>/dev/null)" != "$(file_identity "$REPO_ROOT")" ]; then
  echo "[deploy] DEPLOY_LOCK_FD=${DEPLOY_LOCK_FD} is not the lock of this checkout; unset it"
  exit 1
fi
if ! flock -n "$DEPLOY_LOCK_FD"; then
  echo "[deploy] another deploy or a restore is running on this box; run this one again once it is done"
  exit 1
fi

BUILD="${BUILD:-1}"
# An attestation records when the build ran. With one, a rebuild that changed nothing
# has a new image id, while compose keeps the containers of the old one.
export BUILDX_NO_DEFAULT_ATTESTATIONS=1
APP_IMAGE_WAS_GIVEN="${APP_IMAGE:+yes}"
LOCAL_IMAGE=template-app-image
# Consumed by infra/docker-compose.yml for app, worker, scheduler and the builder.
APP_IMAGE="${APP_IMAGE:-$LOCAL_IMAGE:latest}"
export APP_IMAGE
# The version of the last deploy that succeeded as a whole, what a failed one goes
# back to. A tag, since Docker drops an image once a rebuild takes its only tag away.
LAST_GOOD_IMAGE="$LOCAL_IMAGE:last-good"

if [ "$BUILD" = "0" ] && [ -z "$APP_IMAGE_WAS_GIVEN" ]; then
  echo "[deploy] BUILD=0 requires APP_IMAGE - the local fallback tag exists in no registry"
  exit 1
fi

# Completed with the box's resource profile once .env has passed check_env
# (below); nothing runs compose before that.
COMPOSE=(docker compose --env-file .env -f infra/docker-compose.yml)
PROJECT="$(sed -n 's/^name: //p' infra/docker-compose.yml)"
# pgBackRest's exit codes: the stanza was created by another cluster, and another
# pgBackRest process holds the lock.
PGBACKREST_OTHER_CLUSTER=28
PGBACKREST_LOCK_HELD=50
RESOURCE_PROFILE_PATTERN='^[a-z0-9][a-z0-9_-]*$'

# A new app container gets this long to turn healthy before it is removed. The
# app healthcheck in infra/docker-compose.yml reports one that never answers
# unhealthy sooner (start_period plus retries x interval, about 80s).
APP_HEALTHY_TIMEOUT_SECONDS=120
# How long the nginx workers retired by a reload get to finish the requests they
# still carry to the old app. Only a long-lived connection (a WebSocket) holds
# one longer; it is cut when the old app stops.
NGINX_DRAIN_TIMEOUT_SECONDS=60

nginx_is_running() {
  [ -n "$("${COMPOSE[@]}" ps -q nginx)" ]
}

# nginx routes to whatever /etc/nginx/upstream/app_upstream.inc names (the upstream in
# infra/nginx/main.conf). It is written inside the nginx container, not in the
# checkout: it changes on every deploy. Naming single containers keeps nginx off
# a new one until it is healthy and off an old one before it stops, which
# Docker's service name cannot do - it resolves to every container of the
# service, started or stopping. A reload finishes the requests in flight; a
# restart would drop them.
#
# app_upstream.applied records the pin only once the reload has been sent, so it
# always names what the running nginx routes to: pinned_app_names reads it after
# an interrupted deploy, and infra/nginx/entrypoint.sh restores it when nginx
# restarts.
#
# nginx is started before the app rolls, so one that is not running here is
# stopped or crash-looping: the roll must fail rather than go on unrouted, and
# leave behind an applied pin naming a container it then removes.
route_app_to() {
  if ! nginx_is_running; then
    echo "[deploy] nginx is not running; the app cannot be routed"
    return 1
  fi
  # shellcheck disable=SC2016  # expanded by the shell inside the nginx container
  "${COMPOSE[@]}" exec -T nginx sh -c '
    for host in "$@"; do
      printf "server %s:%s resolve;\n" "$host" "$APP_BACKEND_PORT"
    done > /etc/nginx/upstream/app_upstream.inc.next
    mv /etc/nginx/upstream/app_upstream.inc.next /etc/nginx/upstream/app_upstream.inc
  ' sh "$@" || return 1
  "${COMPOSE[@]}" exec -T nginx nginx -s reload || return 1
  "${COMPOSE[@]}" exec -T nginx sh -c '
    cp /etc/nginx/upstream/app_upstream.inc /etc/nginx/upstream/app_upstream.applied.next
    mv /etc/nginx/upstream/app_upstream.applied.next /etc/nginx/upstream/app_upstream.applied
  ' || return 1
}

# The workers a reload retires keep the requests they already accepted, a body
# still uploading among them, and forward those to the upstream they were
# started with. The old app has to stay up until they are gone.
#
# Only an answer counts: a check that failed says nothing about them.
wait_for_retired_nginx_workers() {
  local deadline=$((SECONDS + NGINX_DRAIN_TIMEOUT_SECONDS)) nginx
  if nginx="$("${COMPOSE[@]}" ps -q nginx)" && [ -z "$nginx" ]; then
    return 0
  fi
  # `nginx -s reload` returns once the master is signalled, before it retires
  # anything.
  sleep 1
  until [ "$("${COMPOSE[@]}" exec -T nginx sh -c \
    'grep -qs "^nginx: worker process is shutting down" /proc/[0-9]*/cmdline || echo drained')" = "drained" ]; do
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "[deploy] nginx workers retired ${NGINX_DRAIN_TIMEOUT_SECONDS}s ago may still hold connections; stopping the old app anyway"
      return 0
    fi
    sleep 1
  done
}

# Healthy by the container's own healthcheck, not the service's: the old
# container is healthy too. A restart counts as a failure - the restart policy
# would otherwise hide a crash loop behind a fresh `starting`.
wait_until_healthy() {
  local container="$1" name="$2"
  local deadline=$((SECONDS + APP_HEALTHY_TIMEOUT_SECONDS))
  local state
  while true; do
    state="$(docker inspect -f '{{.State.Status}} {{.RestartCount}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$container")"
    case "$state" in
      "running 0 healthy") return 0 ;;
      "running 0 starting") ;;
      *)
        echo "[deploy] ${name} is ${state:-gone}"
        return 1
        ;;
    esac
    if [ "$SECONDS" -ge "$deadline" ]; then
      echo "[deploy] ${name} did not turn healthy within ${APP_HEALTHY_TIMEOUT_SECONDS}s"
      return 1
    fi
    sleep 2
  done
}

container_names() {
  local id
  for id in "$@"; do
    docker inspect -f '{{.Name}}' "$id" | sed 's|^/||'
  done
}

# The containers of a service. `ps -a` also lists the one-off ones an operator started
# with `compose run`, which are not part of the stack.
service_ids() {
  local ids id one_off
  ids="$("${COMPOSE[@]}" ps -a -q "$1")" || return 1
  for id in $ids; do
    one_off="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.oneoff"}}' "$id")" || return 1
    if [ "$one_off" = "False" ]; then
      echo "$id"
    fi
  done
}

# The app containers that are running and passing their own healthcheck - the
# only ones nginx may be pinned to. A deploy interrupted mid-roll can leave a
# second container behind that is still starting, unhealthy or crash-looping.
healthy_app_ids() {
  local ids id state
  ids="$(service_ids app)" || return 1
  for id in $ids; do
    state="$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$id")" || return 1
    if [ "$state" = "running healthy" ]; then
      echo "$id"
    fi
  done
}

# The containers the running nginx is pinned to by name, one per line; nothing
# while it routes to the service name. Left behind by a deploy interrupted
# mid-roll.
pinned_app_names() {
  nginx_is_running || return 0
  "${COMPOSE[@]}" exec -T nginx sh -c 'cat /etc/nginx/upstream/app_upstream.applied 2>/dev/null' \
    | sed -n 's/^server \([^: ]*\):.*/\1/p' | grep -vx app || true
}

# The healthy containers that serve: the ones nginx is pinned to when an
# interrupted roll left it pinned to healthy ones - after the cutover that is
# the new container, and the old one it no longer routes to must not come back
# - otherwise every healthy one.
serving_app_ids() {
  local healthy pinned id name serving=""
  healthy="$(healthy_app_ids)" || return 1
  pinned="$(pinned_app_names)"
  if [ -n "$pinned" ]; then
    for id in $healthy; do
      name="$(container_names "$id")" || return 1
      if printf '%s\n' "$pinned" | grep -qxF "$name"; then
        serving="${serving}${id}"$'\n'
      fi
    done
  fi
  if [ -n "$serving" ]; then
    printf '%s' "$serving"
  elif [ -n "$healthy" ]; then
    printf '%s\n' "$healthy"
  fi
}

# Rolls the app to the image given, with no request refused: pin nginx to the
# healthy serving containers, start one more beside them, wait for it to turn
# healthy, move nginx onto it, let the retired nginx workers finish, then stop
# the old containers - gunicorn drains what they still serve within its graceful
# timeout, which the compose stop_grace_period covers - and point nginx back at
# the service name. A new container that never turns healthy is removed without
# having served anything.
#
# Callers test it in an `if`, which switches errexit off for everything inside,
# so every step that must not be skipped checks its own status.
roll_app() {
  local image="$1"
  local all_ids old_ids leftover_ids new_id new_name id count=1

  # A stopped container of the service would be started again by the scale-up
  # below and counted as one of its replicas.
  "${COMPOSE[@]}" rm -f app >/dev/null || return 1

  all_ids="$(service_ids app)" || return 1
  old_ids="$(serving_app_ids)" || return 1
  if [ -n "$old_ids" ]; then
    leftover_ids=""
    for id in $all_ids; do
      if ! printf '%s\n' "$old_ids" | grep -qxF "$id"; then
        leftover_ids="${leftover_ids} ${id}"
      fi
    done
    # nginx is pinned before any leftover stops: an interrupted deploy may have
    # reloaded nginx onto a container without recording it as applied, so what
    # nginx really routes to is known only after this reload.
    # shellcheck disable=SC2046,SC2086  # container ids and names, one word each
    route_app_to $(container_names $old_ids) || return 1
    if [ -n "$leftover_ids" ]; then
      # The workers that reload retired may still carry requests to a leftover;
      # they finish before it stops, and it stops gracefully like any old
      # container.
      wait_for_retired_nginx_workers
      for id in $leftover_ids; do
        echo "[deploy] stopping $(container_names "$id"), left behind by an interrupted deploy and no longer routed to"
        docker stop "$id" >/dev/null || return 1
        docker rm "$id" >/dev/null || return 1
      done
    fi
  else
    # Nothing is verified to serve, so there is nothing to pin nginx to; the
    # containers still count as old ones and stop once the new one is healthy.
    old_ids="$all_ids"
    if [ -n "$old_ids" ]; then
      echo "[deploy] no app container is healthy; the new one takes over once it is"
    fi
  fi
  for id in $old_ids; do
    count=$((count + 1))
  done

  # --no-recreate leaves the serving containers alone and adds one more from the
  # current configuration; --no-deps keeps app-builder out of the CD path.
  if ! APP_IMAGE="$image" "${COMPOSE[@]}" up -d --no-deps --no-recreate --scale "app=${count}" app; then
    echo "[deploy] starting the new app container failed"
    discard_new_app "$old_ids"
    return 1
  fi

  if ! all_ids="$(service_ids app)"; then
    echo "[deploy] the new app container could not be found"
    discard_new_app "$old_ids"
    return 1
  fi
  new_id=""
  for id in $all_ids; do
    printf '%s\n' "$old_ids" | grep -qxF "$id" || new_id="$id"
  done
  if [ -z "$new_id" ]; then
    echo "[deploy] no new app container was started"
    route_app_to app || true
    return 1
  fi
  new_name="$(container_names "$new_id")"
  echo "[deploy] waiting for ${new_name} to turn healthy"

  if ! wait_until_healthy "$new_id" "$new_name"; then
    echo "[deploy] last log lines of ${new_name}:"
    docker logs --tail 50 "$new_id" 2>&1 || true
    discard_new_app "$old_ids"
    return 1
  fi

  if ! route_app_to "$new_name"; then
    echo "[deploy] nginx could not be moved onto ${new_name}"
    discard_new_app "$old_ids"
    return 1
  fi
  if [ -n "$old_ids" ]; then
    wait_for_retired_nginx_workers
    echo "[deploy] stopping the previous app container"
    # shellcheck disable=SC2086  # container ids, one word each
    docker stop $old_ids >/dev/null || return 1
    # shellcheck disable=SC2086
    docker rm $old_ids >/dev/null || return 1
  fi
  route_app_to app || return 1
}

# Removes every app container the roll started, the ones given excepted. nginx
# goes back to those first, and the workers that reload retires finish, since a
# failure after the cutover reload leaves nginx routing to the new container.
# It runs on a path that already failed: when it cannot finish, nginx stays on the
# containers it names, and the next deploy removes the rest.
discard_new_app() {
  local keep="$1" ids id left=""
  if [ -n "$keep" ]; then
    # shellcheck disable=SC2046,SC2086  # container ids and names, one word each
    if ! route_app_to $(container_names $keep); then
      echo "[deploy] nginx could not be moved back; the new app container stays until the next deploy"
      return 0
    fi
    wait_for_retired_nginx_workers
  fi
  ids="$(service_ids app)" || left=yes
  for id in $ids; do
    if ! printf '%s\n' "$keep" | grep -qxF "$id"; then
      docker stop "$id" >/dev/null 2>&1 || true
      docker rm -f "$id" >/dev/null || left=yes
    fi
  done
  # The service name would reach the one that is left.
  if [ -n "$keep" ] && [ -n "$left" ]; then
    echo "[deploy] the new app container could not be removed; nginx stays on the previous one"
    return 0
  fi
  route_app_to app || true
}

# True while the app, the worker and the scheduler all run the image given.
stack_runs() {
  local image="$1" service ids id
  for service in app worker scheduler; do
    ids="$(service_ids "$service")" || return 1
    [ -n "$ids" ] || return 1
    for id in $ids; do
      [ "$(docker inspect -f '{{.Image}}' "$id")" = "$image" ] || return 1
    done
  done
}

# Puts the last good version back on the whole stack, so no two versions of the code
# keep running together. The app goes back whatever the worker does: a fault of the
# box can fail the worker of every version. The previous code then runs against the
# new schema.
roll_back() {
  local failed=""
  if [ -z "$ROLLBACK_IMAGE" ]; then
    echo "[deploy] there is no previous image to roll back to"
    return 0
  fi
  if stack_runs "$(docker image inspect -f '{{.Id}}' "$ROLLBACK_IMAGE")"; then
    echo "[deploy] the whole stack runs the last good image; nothing to roll back"
    return 0
  fi
  echo "[deploy] rolling back to ${ROLLBACK_IMAGE}; the migrations stay applied"
  if ! APP_IMAGE="$ROLLBACK_IMAGE" "${COMPOSE[@]}" up -d --no-deps --wait worker scheduler; then
    echo "[deploy] the worker or the scheduler is not healthy on the previous image either"
    failed=yes
  fi
  if ! roll_app "$ROLLBACK_IMAGE"; then
    echo "[deploy] rolling the app back failed"
    failed=yes
  fi
  if [ -n "$failed" ]; then
    echo "[deploy] THE ROLLBACK IS INCOMPLETE: the stack needs a person"
  else
    echo "[deploy] rolled back"
  fi
}

# Empty when it cannot be read: no server yet, or no migration ever applied.
database_revision() {
  # shellcheck disable=SC2016  # expanded by the shell inside the postgres container
  "${COMPOSE[@]}" exec -T postgres sh -c '
    PGCONNECT_TIMEOUT=5 PGOPTIONS="-c statement_timeout=5s" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
      -tAc "select string_agg(version_num, chr(32)) from alembic_version"
  ' 2>/dev/null || true
}

# compose does not look into a mounted file, and `git checkout` replaced this one: a
# running container still holds the previous one.
redis_runs_shipped_conf() {
  "${COMPOSE[@]}" exec -T redis cat /etc/redis/redis.conf | cmp -s - infra/redis.conf
}

# Starts a second Redis on the shipped file, with the command of the service but an
# empty volume in place of its data. compose publishes no port for it and gives it no
# service name, so nothing talks to it.
redis_conf_starts() {
  local result=0
  REDIS_TRIAL="${PROJECT}-redis-trial"
  if ! "${COMPOSE[@]}" run -d --no-deps --name "$REDIS_TRIAL" -v /data redis >/dev/null \
    || ! wait_until_healthy "$REDIS_TRIAL" "$REDIS_TRIAL"; then
    result=1
    # Redis quotes the setting it refuses, and the password is one.
    docker logs --tail 20 "$REDIS_TRIAL" 2>&1 | grep -v requirepass || true
  fi
  remove_redis_trial
  return "$result"
}

remove_redis_trial() {
  if [ -n "$REDIS_TRIAL" ]; then
    remove_redis_container "$REDIS_TRIAL"
    REDIS_TRIAL=""
  fi
}

# No such container is not a failure.
remove_redis_container() {
  local output
  if ! output="$(docker rm -f -v "$1" 2>&1)"; then
    case "$output" in
      *"No such container"*) ;;
      *) echo "[deploy] could not remove the container $1: ${output}" ;;
    esac
  fi
}

# Says what a failed stanza-create or check means, below pgBackRest's own error.
report_stanza_failure() {
  local command="$1" status="$2"
  if [ "$status" -ne "$PGBACKREST_OTHER_CLUSTER" ]; then
    echo "[deploy] pgbackrest $command failed (exit $status, any error is above)"
  elif [ -z "$REVISION_BEFORE" ]; then
    echo "[deploy] the backup repository belongs to another database, and no migrations were found in this one: on a replacement box restore first (docs/readme/backups.md, Full loss)"
  else
    echo "[deploy] the backup repository belongs to another database, and this one has migrations: do not restore over data you need. After a move to a new major version run stanza-upgrade, otherwise set a PGBACKREST_REPO1_PATH of its own (docs/readme/backups.md, A new major version of PostgreSQL, A new database against an existing bucket)"
  fi
}

# What a deploy leaves behind, printed on every exit, a failed step's included.
report_state() {
  local service id images="" image revision
  echo "[deploy] state:"
  for service in app worker scheduler redis; do
    for id in $(service_ids "$service"); do
      if [ "$service" != "redis" ]; then
        image="$(docker inspect -f '{{.Image}}' "$id")"
        images="${images}${image}"$'\n'
      fi
      echo "[deploy]   $(container_names "$id"): $(docker inspect -f '{{.Config.Image}} ({{.Image}}), {{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$id")"
    done
  done
  if [ "$(printf '%s' "$images" | sort -u | grep -c .)" -gt 1 ]; then
    echo "[deploy]   WARNING: the app, the worker and the scheduler do not run the same image"
  fi
  revision="$(database_revision)"
  if [ -z "$REVISION_BEFORE" ] || [ "$revision" = "$REVISION_BEFORE" ]; then
    echo "[deploy]   database: revision ${revision:-unknown}"
  else
    echo "[deploy]   database: revision ${revision:-unknown}, was ${REVISION_BEFORE} before this deploy; migrations are not rolled back"
  fi
  if [ "$BACKUP_ENABLED" != "true" ]; then
    echo "[deploy]   BACKUPS ARE OFF: losing this box loses the database (BACKUP_ENABLED in .env, docs/readme/backups.md)"
  fi
}

# Every BUILD=0 deploy leaves a tagged sha- image behind, so the disk grows until a
# pull fails. Only this application's images: the box may hold those of others.
prune_images() {
  local ref
  for ref in $(docker image ls --filter "reference=${APP_IMAGE%:*}" --filter "until=168h" --format '{{.Repository}}:{{.Tag}}'); do
    case "$ref" in
      "$APP_IMAGE" | "$LAST_GOOD_IMAGE" | *:"<none>") ;;
      # Refused while a container still uses it.
      *) docker image rm "$ref" || true ;;
    esac
  done
  # What a rebuild on the box left without a tag.
  docker image prune -f --filter "until=168h" --filter "label=com.docker.compose.project=${PROJECT}" || return 1
  docker builder prune -f --filter "until=168h"
}

test -f .env || {
  echo "[deploy] .env is missing on the box - copy .env.example and fill it in"
  exit 1
}
python3 scripts/ops/check_env.py

# RESOURCE_PROFILE names infra/resources/<profile>/, the overlay sizing this
# box: container limits, gunicorn workers, Redis maxmemory and the PostgreSQL
# settings its postgres image is built with. check_env.py above has already
# refused an empty one; it reads .env the way compose does.
RESOURCE_PROFILE="$(python3 scripts/ops/check_env.py --get RESOURCE_PROFILE)"
if ! [[ "$RESOURCE_PROFILE" =~ $RESOURCE_PROFILE_PATTERN ]]; then
  echo "[deploy] RESOURCE_PROFILE=${RESOURCE_PROFILE} is not a profile name (lowercase letters, digits, '-' and '_')"
  exit 1
fi
RESOURCE_PROFILE_DIR="infra/resources/${RESOURCE_PROFILE}"
for required in compose.yml postgres/sizing.conf; do
  if [ ! -f "${RESOURCE_PROFILE_DIR}/${required}" ]; then
    echo "[deploy] ${RESOURCE_PROFILE_DIR}/${required} does not exist - RESOURCE_PROFILE=${RESOURCE_PROFILE} names no complete profile"
    exit 1
  fi
done
COMPOSE+=(-f "${RESOURCE_PROFILE_DIR}/compose.yml")
echo "[deploy] resource profile ${RESOURCE_PROFILE}"

# BACKUP_ENABLED switches the pgBackRest sidecar (profile "backup") on. The
# gate has already refused a value that is not a boolean.
BACKUP_ENABLED="$(python3 scripts/ops/check_env.py --enabled BACKUP_ENABLED)"
if [ "$BACKUP_ENABLED" = "true" ]; then
  COMPOSE+=(--profile backup)
fi

# The nginx configuration this checkout ships is tested in a fresh container
# with the new mounts before anything is rolled: a broken vhost or a missing
# certificate aborts the deploy with the previous stack still serving. It goes
# through the service's entrypoint, which writes app_upstream.inc the way a real
# start does; the upstream is resolved at run time, so the test needs no app
# container and runs on a first deploy too.
echo "[deploy] testing the nginx configuration"
"${COMPOSE[@]}" run --rm --no-deps nginx nginx -t

REVISION_BEFORE=""
REDIS_TRIAL=""
trap 'remove_redis_trial; report_state || true' EXIT

# Until a deploy has succeeded, the version to go back to is the one serving now. It
# is tagged before the build, which may take its only tag. Empty on a first deploy.
ROLLBACK_IMAGE="$LAST_GOOD_IMAGE"
if ! docker image inspect "$LAST_GOOD_IMAGE" >/dev/null 2>&1; then
  # The first line taken in the shell, not with `head`: with two healthy containers
  # its early exit fails the writer, and pipefail the deploy.
  RUNNING_APP="$(serving_app_ids)"
  RUNNING_APP="${RUNNING_APP%%$'\n'*}"
  if [ -z "$RUNNING_APP" ] || ! docker tag "$(docker inspect -f '{{.Image}}' "$RUNNING_APP")" "$LAST_GOOD_IMAGE"; then
    ROLLBACK_IMAGE=""
  fi
fi

# The database image stays box-local in both modes - CD ships application code,
# never the database. It is rebuilt every deploy because `up` reuses an existing
# tag: the image carries postgresql.conf and the resource profile's sizing,
# which the server reads at every start, so a changed setting or a patch release
# of the base image (--pull) reaches the server when `up` below recreates the
# container on the new image - a database restart the serving app rides out
# through pool_pre_ping.
echo "[deploy] building the postgres image"
"${COMPOSE[@]}" build --pull postgres

# A new major version has a PGDATA of its own. Left empty, it would be initialised here
# and the app would serve an empty database beside the real one.
# shellcheck disable=SC2016  # expanded by the shell inside the postgres container
OTHER_CLUSTERS="$("${COMPOSE[@]}" run --rm --no-deps -T -u postgres postgres sh -c '
  [ -e "$PGDATA/PG_VERSION" ] || ls /var/lib/postgresql/*/PG_VERSION /var/lib/postgresql/*/*/PG_VERSION 2>/dev/null || true
')"
if [ -n "$OTHER_CLUSTERS" ]; then
  echo "[deploy] this version of PostgreSQL has no data yet, and the volume holds another cluster: ${OTHER_CLUSTERS//$'\n'/ }"
  echo "[deploy] move the data first: docs/readme/backups.md, A new major version of PostgreSQL"
  exit 1
fi

if [ "$BUILD" = "1" ]; then
  echo "[deploy] building ${APP_IMAGE} on the box"
  "${COMPOSE[@]}" build app-builder
else
  echo "[deploy] pulling ${APP_IMAGE}"
  "${COMPOSE[@]}" pull app
fi

# A killed deploy or a failed removal leaves the trial container behind, and a deploy
# with an unchanged file tries nothing that would take it away.
remove_redis_container "${PROJECT}-redis-trial"

# Before `up`, which recreates Redis on the new file as well when its service changed.
if ! redis_runs_shipped_conf; then
  echo "[deploy] trying infra/redis.conf in a throwaway container"
  if ! redis_conf_starts; then
    echo "[deploy] Redis does not start on infra/redis.conf; the running one was not touched"
    exit 1
  fi
fi

echo "[deploy] starting data services"
"${COMPOSE[@]}" up -d --wait postgres redis
if ! redis_runs_shipped_conf; then
  echo "[deploy] infra/redis.conf changed; recreating redis"
  "${COMPOSE[@]}" up -d --no-deps --force-recreate --wait redis
fi
REVISION_BEFORE="$(database_revision)"

if [ "$BACKUP_ENABLED" = "true" ]; then
  # The outer timeout bounds the compose CLI only and killing it leaves pgBackRest running
  # in the container (its db-timeout is longer), so the inner timeout bounds the process
  # itself. check's has to outlast archive-timeout in pgbackrest.conf, or a slow bucket
  # reads as a killed check.
  echo "[deploy] creating and checking the pgBackRest stanza"
  # An existing data volume never gets the directories made at image build time,
  # and pgBackRest turns file logging off when its log directory is missing.
  timeout 60 "${COMPOSE[@]}" exec -T -u postgres postgres mkdir -p \
    /var/lib/postgresql/pgbackrest/log \
    /var/lib/postgresql/pgbackrest/spool \
    /var/lib/postgresql/pgbackrest/state
  # A segment on its way to the repository holds a lock for a moment, the nightly backup
  # and expire one for hours. After the attempts check decides: it takes no lock and
  # fails on a stanza that is missing or of another cluster.
  for pause in 5 5 ""; do
    stanza_status=0
    timeout 300 "${COMPOSE[@]}" exec -T -u postgres postgres timeout 280 pgbackrest --stanza=main stanza-create || stanza_status=$?
    if [ "$stanza_status" -ne "$PGBACKREST_LOCK_HELD" ] || [ -z "$pause" ]; then
      break
    fi
    sleep "$pause"
  done
  if [ "$stanza_status" -eq "$PGBACKREST_LOCK_HELD" ]; then
    echo "[deploy] a backup, an expire or archiving holds pgBackRest's lock, or its lock file cannot be opened (see the error above): stanza-create is skipped, the check below covers the stanza"
  elif [ "$stanza_status" -ne 0 ]; then
    report_stanza_failure stanza-create "$stanza_status"
    exit 1
  fi
  # The archive wrapper ships WAL only once this marker exists, so the init
  # server of a fresh volume never fails archiving before the stanza is there;
  # check needs the wrapper to ship, hence the marker comes first.
  timeout 60 "${COMPOSE[@]}" exec -T -u postgres postgres touch /var/lib/postgresql/pgbackrest/state/stanza-ready
  check_status=0
  timeout 350 "${COMPOSE[@]}" exec -T -u postgres postgres timeout 330 pgbackrest --stanza=main check || check_status=$?
  if [ "$check_status" -ne 0 ]; then
    report_stanza_failure check "$check_status"
    if [ "$stanza_status" -eq "$PGBACKREST_LOCK_HELD" ]; then
      echo "[deploy] stanza-create could not run: if the repository has no stanza yet, deploy again once the backup or the expire is done (docs/readme/backups.md, Why expire runs on its own, says how to stop an expire)"
    fi
    exit 1
  fi
  # check passes on a segment name the repository holds from another history while every
  # push fails. A failure stops the deploy here, with the app still serving: a migration
  # could not be undone from a backup.
  if ! timeout 350 "${COMPOSE[@]}" exec -T -u postgres postgres timeout 330 wait-archiver; then
    echo "[deploy] PostgreSQL does not archive its WAL (see above): no migration was applied and the app was not touched"
    exit 1
  fi
  "${COMPOSE[@]}" up -d --no-deps backup
else
  # Removes a sidecar left by an earlier enabled deploy; a no-op otherwise.
  "${COMPOSE[@]}" --profile backup rm -sf backup
fi

echo "[deploy] applying migrations before any new code serves traffic"
"${COMPOSE[@]}" run --rm --no-deps app alembic upgrade head

# Before the roll, which relies on the running nginx reading app_upstream.inc.
# Starts nginx on the first deploy; later a no-op unless the nginx service
# itself changed in infra/docker-compose.yml or in the resource profile's
# overlay (its image, its mounts, its environment, its limits), which recreates
# it and drops the connections it holds.
"${COMPOSE[@]}" up -d --no-deps nginx

echo "[deploy] rolling the app"
if ! roll_app "$APP_IMAGE"; then
  echo "[deploy] rolling the app failed"
  roll_back
  exit 1
fi

# The worker and the scheduler are recreated in place: nothing waits on them
# synchronously, tasks queue in Redis while they restart, and taskiq has no
# duplicate-fire protection, so two schedulers side by side would fire every
# cron twice.
echo "[deploy] rolling the worker and the scheduler"
if ! "${COMPOSE[@]}" up -d --no-deps --wait worker scheduler; then
  echo "[deploy] the worker or the scheduler did not become healthy"
  roll_back
  exit 1
fi
docker tag "$APP_IMAGE" "$LAST_GOOD_IMAGE"

echo "[deploy] pruning this application's images and build cache unused for a week"
# The deploy has worked by now: a failure here is no more than a warning.
prune_images || echo "[deploy] WARNING: pruning failed; old images stay on the disk"

echo "[deploy] done"
"${COMPOSE[@]}" ps
