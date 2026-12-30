#!/usr/bin/env bash
# Deploys the stack on this box.
#   BUILD=1 (default)  build the application image here (`make deploy-prod`)
#   BUILD=0            pull APP_IMAGE, the image CI built and pushed (CD)
#
# Data services first, then migrations, then the application: a failed migration leaves the
# previous app serving.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$REPO_ROOT"

# One deploy at a time, locked on the checkout directory. CD takes the lock before it moves
# the checkout and passes the descriptor on: a new one would wait for its own parent.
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
# An attestation records the build time, so a rebuild that changed nothing would have a new
# image id.
export BUILDX_NO_DEFAULT_ATTESTATIONS=1
APP_IMAGE_WAS_GIVEN="${APP_IMAGE:+yes}"
LOCAL_IMAGE=template-app-image
# Read by infra/docker-compose.yml.
APP_IMAGE="${APP_IMAGE:-$LOCAL_IMAGE:latest}"
export APP_IMAGE
# The version a failed deploy goes back to. A tag, since Docker drops an image that lost
# its only one.
LAST_GOOD_IMAGE="$LOCAL_IMAGE:last-good"

if [ "$BUILD" = "0" ] && [ -z "$APP_IMAGE_WAS_GIVEN" ]; then
  echo "[deploy] BUILD=0 requires APP_IMAGE - the local fallback tag exists in no registry"
  exit 1
fi

# Completed with the resource profile below, once check_env has passed.
COMPOSE=(docker compose --env-file .env -f infra/docker-compose.yml)
PROJECT="$(sed -n 's/^name: //p' infra/docker-compose.yml)"
# pgBackRest's exit codes.
PGBACKREST_OTHER_CLUSTER=28
PGBACKREST_LOCK_HELD=50
RESOURCE_PROFILE_PATTERN='^[a-z0-9][a-z0-9_-]*$'

# Longer than the app healthcheck needs to report a container that never answers (about 80s).
APP_HEALTHY_TIMEOUT_SECONDS=120
# For the requests that retired nginx workers still carry to the old app. Only a long-lived
# connection (a WebSocket) takes longer, and it is cut.
NGINX_DRAIN_TIMEOUT_SECONDS=60

nginx_is_running() {
  [ -n "$("${COMPOSE[@]}" ps -q nginx)" ]
}

# Points nginx at the containers given, through the upstream file that main.conf includes.
# Docker's service name resolves to every container, starting and stopping ones too.
#
# app_upstream.applied is written after the reload, so it names what nginx really routes to:
# pinned_app_names and infra/nginx/entrypoint.sh read it after an interruption. An nginx
# that is not running fails the roll, which would otherwise go on unrouted.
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

# Workers retired by a reload forward the requests they accepted, a body still uploading
# among them, to the old upstream, so the old app stays up until they are gone. A check that
# failed says nothing about them.
wait_for_retired_nginx_workers() {
  local deadline=$((SECONDS + NGINX_DRAIN_TIMEOUT_SECONDS)) nginx
  if nginx="$("${COMPOSE[@]}" ps -q nginx)" && [ -z "$nginx" ]; then
    return 0
  fi
  # `nginx -s reload` returns before the master retires anything.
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

# By the container's own healthcheck: the old one keeps the service healthy. A restart is a
# failure, or a crash loop would hide behind a fresh `starting`.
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

# Without the one-off containers of `compose run`, which `ps -a` lists too.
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

# An interrupted roll can leave a container that is still starting or crash-looping.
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

# The containers nginx is pinned to by an interrupted roll, one per line; nothing while it
# routes to the service name.
pinned_app_names() {
  nginx_is_running || return 0
  "${COMPOSE[@]}" exec -T nginx sh -c 'cat /etc/nginx/upstream/app_upstream.applied 2>/dev/null' \
    | sed -n 's/^server \([^: ]*\):.*/\1/p' | grep -vx app || true
}

# The healthy containers nginx is pinned to, otherwise every healthy one. After the cutover
# of an interrupted roll the old container is healthy too and must not come back.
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

# Rolls the app to the image given with no request refused: gunicorn drains the old
# container within its graceful timeout. A new container that never turns healthy is removed
# without serving.
#
# Callers test it in an `if`, which switches errexit off inside: every step checks its own
# status.
roll_app() {
  local image="$1"
  local all_ids old_ids leftover_ids new_id new_name id count=1

  # The scale-up below would start a stopped container and count it as a replica.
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
    # Before any leftover stops: an interrupted deploy may have reloaded nginx onto a container
    # without recording it.
    # shellcheck disable=SC2046,SC2086  # container ids and names, one word each
    route_app_to $(container_names $old_ids) || return 1
    if [ -n "$leftover_ids" ]; then
      wait_for_retired_nginx_workers
      for id in $leftover_ids; do
        echo "[deploy] stopping $(container_names "$id"), left behind by an interrupted deploy and no longer routed to"
        docker stop "$id" >/dev/null || return 1
        docker rm "$id" >/dev/null || return 1
      done
    fi
  else
    # Nothing is verified to serve; these stop once the new one is healthy.
    old_ids="$all_ids"
    if [ -n "$old_ids" ]; then
      echo "[deploy] no app container is healthy; the new one takes over once it is"
    fi
  fi
  for id in $old_ids; do
    count=$((count + 1))
  done

  # --no-recreate leaves the serving containers alone, --no-deps keeps app-builder out.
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

# Removes the app containers the roll started, all but the ones given. nginx goes back to
# those first, since a failure after the cutover leaves it on the new one. When it cannot
# finish, nginx stays where it is and the next deploy removes the rest.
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

# Puts the last good version back on the whole stack, so that no two versions keep running
# together. The app goes back whatever the worker does: a fault of the box fails the worker
# of every version. The previous code then runs against the new schema.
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

# Empty before the first migration or without a server.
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

# Starts a second Redis on the shipped file with the service's command and an empty volume.
# It has no port and no service name, so nothing talks to it.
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

# Printed on every exit, a failed step's included.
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

# Every BUILD=0 deploy leaves a tagged image, until a pull fails on a full disk. Only this
# application's images: the box may hold others.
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

BACKUP_ENABLED="$(python3 scripts/ops/check_env.py --enabled BACKUP_ENABLED)"
if [ "$BACKUP_ENABLED" = "true" ]; then
  COMPOSE+=(--profile backup)
fi

# In a fresh container with the new mounts, before anything is rolled. Through the service's
# entrypoint, which writes app_upstream.inc; names resolve at run time, so no app is needed.
echo "[deploy] testing the nginx configuration"
"${COMPOSE[@]}" run --rm --no-deps nginx nginx -t

REVISION_BEFORE=""
REDIS_TRIAL=""
trap 'remove_redis_trial; report_state || true' EXIT

# Before the first successful deploy it is the version serving now, tagged before the build
# takes its only tag. Empty on a first deploy.
ROLLBACK_IMAGE="$LAST_GOOD_IMAGE"
if ! docker image inspect "$LAST_GOOD_IMAGE" >/dev/null 2>&1; then
  # Not `head`: its early exit fails the writer, and pipefail the deploy.
  RUNNING_APP="$(serving_app_ids)"
  RUNNING_APP="${RUNNING_APP%%$'\n'*}"
  if [ -z "$RUNNING_APP" ] || ! docker tag "$(docker inspect -f '{{.Image}}' "$RUNNING_APP")" "$LAST_GOOD_IMAGE"; then
    ROLLBACK_IMAGE=""
  fi
fi

# Built here in both modes, on every deploy: the image carries postgresql.conf and the
# profile's sizing, and `up` reuses an existing tag. --pull brings patch releases. The app
# rides out the restart through pool_pre_ping.
echo "[deploy] building the postgres image"
"${COMPOSE[@]}" build --pull postgres

# A new major version has a PGDATA of its own. Left empty, it would be initialised, and the
# app would serve an empty database beside the real one.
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

# Left by a killed deploy; one with an unchanged file would not remove it.
remove_redis_container "${PROJECT}-redis-trial"

# Before `up`, which recreates Redis on the new file when its service changed.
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
  # The outer timeout kills only the compose CLI, the inner one pgBackRest itself. The one of
  # check outlasts archive-timeout in pgbackrest.conf, or a slow bucket reads as a failure.
  echo "[deploy] creating and checking the pgBackRest stanza"
  # An existing volume lacks the image's directories, and without its log directory
  # pgBackRest turns file logging off.
  timeout 60 "${COMPOSE[@]}" exec -T -u postgres postgres mkdir -p \
    /var/lib/postgresql/pgbackrest/log \
    /var/lib/postgresql/pgbackrest/spool \
    /var/lib/postgresql/pgbackrest/state
  # A segment on its way holds the lock for a moment, the nightly jobs for hours. After the
  # attempts check decides: it takes no lock and fails on a missing or foreign stanza.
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
  # The archive wrapper ships WAL only once this marker exists, and check needs it to ship.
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
  # check can pass while every push fails (see wait-archiver). It stops the deploy with the
  # app still serving: a migration could not be undone from a backup.
  if ! timeout 350 "${COMPOSE[@]}" exec -T -u postgres postgres timeout 330 wait-archiver; then
    echo "[deploy] PostgreSQL does not archive its WAL (see above): no migration was applied and the app was not touched"
    exit 1
  fi
  "${COMPOSE[@]}" up -d --no-deps backup
else
  # Removes a sidecar left by a deploy with backups on.
  "${COMPOSE[@]}" --profile backup rm -sf backup
fi

echo "[deploy] applying migrations before any new code serves traffic"
"${COMPOSE[@]}" run --rm --no-deps app alembic upgrade head

# Before the roll, which relies on nginx reading app_upstream.inc. Recreates nginx, and drops
# its connections, only when its service or the profile's overlay changed.
"${COMPOSE[@]}" up -d --no-deps nginx

echo "[deploy] rolling the app"
if ! roll_app "$APP_IMAGE"; then
  echo "[deploy] rolling the app failed"
  roll_back
  exit 1
fi

# In place: tasks queue in Redis meanwhile, and two schedulers would fire every cron twice.
echo "[deploy] rolling the worker and the scheduler"
if ! "${COMPOSE[@]}" up -d --no-deps --wait worker scheduler; then
  echo "[deploy] the worker or the scheduler did not become healthy"
  roll_back
  exit 1
fi
docker tag "$APP_IMAGE" "$LAST_GOOD_IMAGE"

echo "[deploy] pruning this application's images and build cache unused for a week"
# The deploy has worked by now.
prune_images || echo "[deploy] WARNING: pruning failed; old images stay on the disk"

echo "[deploy] done"
"${COMPOSE[@]}" ps
