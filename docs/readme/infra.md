# Infrastructure and Operations

## Services and Ports

Only **Nginx** is published on a public address. The services talk to each other
over the `app-network` bridge by service name; Postgres and Redis are also
published on the host's loopback, so a server's data stores are one SSH tunnel
away.

| Service | Port | Host exposure |
|---|---|---|
| Nginx | 80 / 443 | **Public** (`0.0.0.0` and `[::]`) — proxies to `app:8001`; dev publishes `8000` instead |
| App | 8001 | Internal only (dev: `127.0.0.1:8001` for direct access) |
| Postgres | 5432 | `127.0.0.1:${POSTGRES_HOST_PORT:-5432}`, every environment |
| Redis | 6379 | `127.0.0.1:${REDIS_HOST_PORT:-6379}`, every environment |

`POSTGRES_HOST_PORT` / `REDIS_HOST_PORT` move only the host side of those binds,
for a server where the default port is taken; `POSTGRES_PORT` / `REDIS_PORT` stay
what the app dials inside the network. Loopback binds cannot be reached from the
network, so the Docker iptables/UFW bypass does not apply — see
`docs/readme/security.md` → *Host Port Exposure (Docker & UFW)*.

Configs live in `infra/` (compose, nginx, dockerfiles, redis/postgres, requirements).

## IPv6

`app-network` carries an IPv6 subnet beside the IPv4 one, so a client that connects
over IPv6 reaches Nginx with its own address. On an IPv4-only network Docker proxies
such a connection and Nginx sees the network's gateway: every IPv6 visitor then
shares one rate limit.

- The IPv6 subnet is private (`fd…::/64`), pinned in `infra/docker-compose.yml` and
  derived from the project name by `make init-project`, so two forks on one host do
  not collide. The gateways stay outside `TRUST_PROXY_HOSTS` and are denied on
  `/ready/` and `/health/`: Docker still proxies from there when its `ip6tables` is
  off, and for connections from the host itself.
- The kernel must have IPv6. With `ipv6.disable=1` on its command line Docker refuses
  to create the network (`Cannot read IPv6 setup for bridge`) and Nginx refuses
  `listen [::]:80`; there, delete `enable_ipv6` and the IPv6 `ipam` entry, and the
  `listen [::]:` lines in `infra/nginx/`. A host with IPv6 only switched off by the
  `disable_ipv6` sysctl needs no change.
- Docker turns on IPv6 forwarding on the host, and a kernel that forwards stops
  accepting router advertisements. Ubuntu's `systemd-networkd` reads them itself and
  keeps its route; a host whose IPv6 route comes from the kernel needs
  `net.ipv6.conf.<interface>.accept_ra=2`.
- A deploy does not apply a change of `app-network`: Compose leaves a network in use
  as it is and prints a warning. Take the stack down (`make down`) and deploy again.

## Containers
- **Postgres:** `infra/postgres/Dockerfile`, stores data in volume. The image carries `infra/postgres/postgresql.conf` and the server reads it at every start (`-c config_file=`), so a changed setting reaches an existing database on the next deploy, which rebuilds the image with `--pull` and recreates the container. The file ends with `include_dir '/etc/postgresql/conf.d'`; a deploy builds the image with its resource profile's sizing in that directory (see *Resource profiles* below), and built without one the directory is empty.
- **App:** Uvicorn/Gunicorn serving FastAPI under a non-root runtime user.
- **Worker:** Runs `WORKER_PROCESSES` taskiq worker processes (2, set in `infra/docker-compose.yml`; each has its own database pools) consumed from Redis Streams, with `IdempotencyReceiver` for worker-side dedup (a running task holds a claim it renews every 20 seconds, so a second delivery of the same task id is skipped however long the first one runs) and `--max-async-tasks 20` concurrency per process (mirrored by the `tasks_engine` pool in `src/core/database/engine.py` and by `STREAM_READ_COUNT` in `taskiq_worker/broker.py`). A message of a task the process does not know, as when the old worker receives a task of the new release during a deploy, stays unacked and is handed out again after at least ten minutes, to any process; at the twelfth delivery (`MAX_UNKNOWN_TASK_DELIVERIES`) it is dropped and reported. A consumer group is created at the first message of the stream, so nothing sent before the first worker started, or after Redis lost its data, is skipped; a group deleted or renamed by hand replays whatever the stream still holds. A Redis outage does not stop running tasks: the process logs one line at its start and one at its end, and creates the consumer group again if Redis came back without its data. A task that finishes while Redis is away can store neither its completion marker nor its ack, so its message comes back about ten minutes after it was delivered and the task runs again: a mail sent in that window may go out twice. After an outage longer than 60 seconds the claims of running tasks have expired, so another process can also start a task that has already been running for over ten minutes, until its claim is renewed (up to 20 seconds after Redis is back). Whatever a process never acked is reclaimed the same way, by a scan (`ReconnectingStreamBroker`) that continues where the last one ended, so messages left pending do not hide the ones behind them.
- **Scheduler:** Fires periodic tasks (`schedule=[{"cron": "..."}]` on the task decorator) into the stream, including the outbox sweeper (every minute, taking only rows older than `SWEEPER_GRACE` so it does not race a row's own after-commit publish; one run drains the backlog batch by batch and stops at a Redis that is unreachable or refuses writes, which costs a row no attempt) and purge (daily) tasks, and fires delayed retries written by `RetryMiddleware`; exactly one instance runs. Its healthcheck asserts a heartbeat the scheduler loop writes to Redis at every schedule update, once a minute, under a key named after the container (`taskiq_worker/heartbeat.py`), so a wedged loop turns the container unhealthy even while Redis answers.
- **Nginx:** Reverse proxy to app with template security headers.
- **Backup (optional):** the `backup` compose service, profile `backup`, switched on by `BACKUP_ENABLED=true` (`deploy.sh` adds the profile). It runs the postgres image under supercronic with `infra/backup/crontab` (full backup Sundays, differential the other days, 22:00 UTC; an archive check at minute 17 of every hour; expire at 00:00 UTC), sharing the `postgres-data` volume and the `postgres-socket` volume (the unix socket pgBackRest connects through) with the server. Repository keys live in `.env.backup`, loaded into postgres and the sidecar only. The server archives WAL with `archive_command` `pgbackrest-archive-push`; the volume `postgres-data` also holds pgBackRest's spool, log and state under `/var/lib/postgresql/pgbackrest`. Operations: [backups.md](backups.md).
- **Redis:** Cache backend with password; also the taskiq broker (Streams), the retry schedule source for delayed retries, and storage for `IdempotencyReceiver` dedup markers — no task result backend.

## Resource profiles
Boxes differ in size, so the sizing is not in the base files. `infra/docker-compose.yml`, `infra/postgres/postgresql.conf` and `infra/redis.conf` carry the local default (what a stack with an empty `RESOURCE_PROFILE` runs, `make run-dev` always); a deploy replaces them with the profile its `.env` names in `RESOURCE_PROFILE`:

```
infra/resources/<profile>/
  compose.yml          # overlay: cpus/memory limits for postgres, app, worker,
                       # scheduler, nginx, redis and the backup sidecar;
                       # postgres shm_size and the
                       # RESOURCE_PROFILE build arg; the app's WEB_CONCURRENCY
                       # (gunicorn workers); redis --maxmemory; optionally
                       # the worker's WORKER_PROCESSES
  postgres/sizing.conf # shared_buffers, effective_cache_size, work_mem,
                       # maintenance_work_mem, max_connections, max_wal_size,
                       # parallel workers
```

Two ship: `stage` (a 4 CPU / 8 GB box: today's base values, `max_connections` raised to 150) and `production` (8 CPU / 16 GB, `max_connections` 180). `infra/deploy/deploy.sh` runs `check_env.py` first, which refuses an empty `RESOURCE_PROFILE`; it then reads the value (`check_env.py --get RESOURCE_PROFILE`), refuses a name outside `[a-z0-9][a-z0-9_-]*` or a profile missing either file, and adds `-f infra/resources/<profile>/compose.yml` to every compose call it makes. The overlay passes the profile name to the postgres build as `RESOURCE_PROFILE`, and `infra/postgres/Dockerfile` copies `postgres/*.conf` of that profile into `/etc/postgresql/conf.d`, which `postgresql.conf` includes last, so the profile wins. The sizing is baked into the image, not mounted: the deploy rebuilds postgres every time, and the build mounts only the selected profile's `postgres/` directory, so that directory alone joins the build cache key. A changed sizing file of the box's own profile gives a new image and `up` recreates the server on it; an edit to another profile or to any `compose.yml` rebuilds from cache and leaves the server running.

The Makefile does the same for every target built on its plain compose command (`make run`, `make build`, `make down`, ...): when `.env` carries a non-empty `RESOURCE_PROFILE` it appends that overlay, so an operator using `make` on a box keeps the box's sizing. `make run-dev` never takes one.

Adding a profile for a new box size:
1. Copy the closest profile directory to `infra/resources/<name>/` and set the postgres `build.args.RESOURCE_PROFILE` in its `compose.yml` to `<name>` (`tests/unit/test_docker_compose_config.py` checks it).
2. Size the limits so the memory limits, with **two** app containers (a deploy runs both during the roll), stay under the box's RAM with room for the host.
3. Size PostgreSQL from its container limit: `shared_buffers` about 25%, `effective_cache_size` about 75%. `max_connections` covers every pool that can be open at once: 2 app containers x `WEB_CONCURRENCY` x the API pool (`DB_POOL_SIZE` + `DB_MAX_OVERFLOW`), the worker's `WORKER_PROCESSES` x (its tasks pool, `DB_TASKS_POOL_SIZE` + `DB_TASKS_MAX_OVERFLOW`, which equals `--max-async-tasks`, + the API pool), the scheduler's two pools, one migration and one operator's `psql`, and leaves about ten more as headroom. `tests/unit/test_docker_compose_config.py` checks the sum without the headroom.
4. Keep the redis `command` the base one with `--maxmemory` appended, about half the redis memory limit (an RDB/AOF rewrite forks).
5. Set `RESOURCE_PROFILE=<name>` in that box's `.env`.

A plain `docker compose` on a box that creates or recreates containers (`up`, `run`, `build`) must carry the overlay, `-f infra/docker-compose.yml -f infra/resources/<profile>/compose.yml`, or it puts the stack back on the local default limits and builds postgres without the profile; `exec`, `logs` and `ps` are unaffected. Prefer `make deploy-prod` / `make deploy-image`, or the `make` targets above.

Rollout: `RESOURCE_PROFILE` is a key of `.env.example`, so every deployed box's `.env` carries it (and names an existing profile) before the change that introduces profiles is merged; the deploy gate refuses a box without it. The first deploy with a profile whose values differ from what the box ran recreates postgres (a new image), redis (a new command) and nginx (new limits) - a database restart the app rides out, and the connections nginx holds dropped once.

## Redis, not Valkey
The template runs Redis 8 from the official image, unmodified. Redis 8 is
available under AGPLv3 next to RSALv2 and SSPLv1. The AGPL obligations attach
to modifying the server and offering it over a network, or to redistributing
it; running the stock image as a backing service does neither.

Valkey (the BSD-3 Linux Foundation fork of Redis 7.2) is protocol-compatible
with everything the application does: `redis-py`, `taskiq-redis`, the Lua
scripts (`redis.call` works unchanged), `INFO memory` behind `/health/`. Valkey
9.1 is still not a drop-in swap here:

- It refuses to start on `aof-load-corrupt-tail-max-size` in
  `infra/redis.conf` and has no equivalent setting. Without it a host crash
  that leaves a malformed command at the AOF tail keeps the instance down, and
  the app and worker with it, until someone repairs the file by hand.
- That repair is harder than the server's error message suggests:
  `valkey-check-aof --fix` on the manifest misreads the Valkey RDB base file as
  broken and repairs nothing (9.1.2 and 9.2.0-rc1). It works only when run on
  the newest `*.incr.aof` file directly.
- It cannot load an RDB written by Redis 8 (`Can't handle RDB format version`),
  so the choice is made when a project starts: a volume written by one does not
  load in the other.

Switching is worth revisiting once Valkey gains a corrupt-tail setting. It then
means `valkey/valkey` as the image, `valkey-server` in the compose `command:`
(the image's entrypoint drops root only for that name; started as
`redis-server` the server runs as root) and the directive above removed. The
image's `redis-cli` symlink keeps the healthcheck and `make redis-cli` working,
`REDISCLI_AUTH` stays (valkey-cli reads it, and
`tests/unit/test_docker_compose_config.py` pins it), and the application code,
the `REDIS_*` settings and the `redis://` URLs stay as they are.

## Cache Operations
The cache layer (`src/core/cache/`) runs on `app.state.redis_client`, the
application client created in `src/main/lifespan.py` and shared with auth token
storage and the health probe, unless `CACHE_REDIS_URL` is set: then the API
lifespan and the worker each open a client on that instance and ping it at
startup, so a wrong URL fails either process, and only the cache uses it. With
`CACHE_ENABLED=false` neither opens one.

The rate limiter runs on the application client: `lifespan` hands it to
`FastAPILimiter.init`. The pools that open connections, per container:

- API: the application client and the broker (`.kiq()`), plus the cache client
  with `CACHE_REDIS_URL`.
- Worker: the broker, the retry schedule source (`RetryMiddleware` writes
  retries onto it), the tasks client (`get_tasks_redis_singleton`) and the
  deduplication client (`get_marker_redis_singleton`), plus the cache client with
  `CACHE_REDIS_URL`.
- Scheduler: the broker, the retry schedule source and the heartbeat client.

Size `maxclients` of each instance from that count, not from one pool per
process; the cache clients count against the cache instance only. The
application, tasks, deduplication and cache clients come from `create_redis_client`
and hold at most `REDIS_MAX_CONNECTIONS` (50) connections each per process. The
broker, the retry source and the scheduler's heartbeat client have pools of their
own, and the scheduler healthcheck opens one connection per probe.

A command that finds no free connection waits up to 5 seconds. The queue is not
fair: a caller that has just arrived may take a freed connection before one that
waits. None of these clients runs a blocking command (the broker reads its stream on
its own pool), so a full pool means a burst or a Redis that answers slowly. When the
wait runs out the call fails with `MaxConnectionsError`: the cache and the rate
limiter fall back as in an outage and report `Redis connection pool is full` to
Sentry instead of `Redis is degraded`, a cache invalidation answers 503 and
everything else 500. Code that needs a blocking command or a subscription opens a
client of its own.

- Keep `maxmemory-policy noeviction` (`infra/redis.conf`). One instance holds
  sessions and refresh-token state, OTP and one-time challenges, rate-limit
  windows and the task queue next to the cache, and none of those may disappear
  to make room: an evicted session logs a user out and an evicted stream entry is
  a task that never runs (a cache version counter, by contrast, may go: a missing
  counter is a miss, never a stale hit). Under `noeviction` a full Redis refuses
  writes with `OOM` instead, which fails loudly everywhere but in the cache and
  the rate limiter: the cache drops its writes while hits keep serving and
  invalidation keeps working, the limiter falls back to its per-process
  in-memory window, and both report to Sentry. Watch
  for it before it happens: `/health/` reports `redis_memory_used_ratio` and
  turns `degraded` at 90% of `maxmemory` (`--maxmemory` in the deploy's resource
  profile, `infra/redis.conf` locally). When the cache outgrows its share, move
  it to a separate instance with an eviction policy (see `CACHE_REDIS_URL` above)
  rather than turning eviction on here.
- Version counters are safe to evict. A read that finds any counter of its key
  missing is a miss, `invalidate()`/`invalidate_tags()` delete counters, and the
  reservation made on a miss starts the missing ones with a new generation from
  the Redis server clock (`TIME`, microseconds), so a recreated counter never
  addresses a value stored under an earlier generation. A value is stored only
  while every counter still holds its reserved generation. The one way a
  generation repeats is that clock moving backwards - a manual clock change, or a
  failover onto a replica whose clock lags - and the exposure is bounded by the
  value ttl.
- A counter a reservation starts expires after five minutes
  (`RESERVATION_TTL_SECONDS`) unless a value is stored under it, so requests that
  store nothing, such as a scan over missing ids, do not fill a Redis that evicts
  nothing. A value that takes longer than that to compute may not be stored.
- The cache's Lua scripts (`src/core/cache/scripts/*.lua`) address multiple keys
  per invocation without hash tags, so as written they run correctly against a
  single Redis instance but not against a sharded Redis Cluster — a cluster
  deployment needs hash-tagged keys (or a separate non-clustered instance for the
  cache) before this layer would work unmodified. Tags widen this: a read of a
  tagged entry resolves the namespace counter, every tag counter, and the value
  key in one script, so all of them must hash to the same slot.

## Prerequisites
- Python 3.14 (for local scripts/hooks)
- Docker
- Docker Compose

## Quick Start
```bash
cp .env.example .env   # main env
make run-dev          # dev images + autoreload, exposes 8000 via nginx
# or:
make run              # prod-like build
make migrate          # required on first run - the stack never migrates itself
```

Open:
- App via Nginx: http://localhost:8000
- Docs: http://localhost:8000/docs
- Direct app (bypass Nginx): http://localhost:8001/docs — **dev only** (`make
  run-dev`); the base/prod stack does not publish the app port.

## Common Commands
```bash
make                  # list every target with its description
make run-dev          # build+up with override (reload)
make run              # build+up prod-like
make logs             # tail all services
make logs s=app       # tail one service
make migrate          # alembic upgrade head
make migration m="add users table"  # create alembic revision
make test             # pytest
make test-cov         # pytest + coverage
make lint             # pre-commit hooks
make down             # stop stack
make clean            # remove stack + volumes/images/orphans
```

## Logs on a Server
`app`, `worker` and `scheduler` log to the host journal (`logging: journald` in
`infra/docker-compose.yml`, tag `docker/<container>`, field `COM_DOCKER_COMPOSE_SERVICE`
from the compose service label), so the logs of a container a
deploy replaced stay readable; `make logs` and `docker logs` read a container while
it exists. The other services keep Docker's default driver (`local`, rotated, set by
`infra/ansible`). On the server, as `ops` with sudo (or a member of `systemd-journal` or
`adm` without it):

```bash
sudo journalctl COM_DOCKER_COMPOSE_SERVICE=app --since "2 hours ago"   # every app container, before and after a roll
sudo journalctl COM_DOCKER_COMPOSE_SERVICE=worker --since today -f
sudo journalctl COM_DOCKER_COMPOSE_SERVICE=worker --since today -g <task-id>   # every line of one task
sudo journalctl COM_DOCKER_COMPOSE_SERVICE=scheduler -p err --since "2026-01-10 14:00" --until "2026-01-10 15:00"
sudo journalctl CONTAINER_NAME=fastapi-template-app-2 -n 50          # one container
sudo journalctl -o json COM_DOCKER_COMPOSE_SERVICE=worker -n 1        # every field
sudo journalctl --disk-usage
```

The application writes ERROR and above to stderr and the rest to stdout, and journald
keeps the stream as the priority: `-p err` finds the errors of `app` and `worker`,
tracebacks included. Two streams are read separately, so lines written within the same
moment may swap places; order them by their timestamp or follow one request id. The
processes that are not ours print every level to stderr, so `-p err` also shows the start
and stop lines of the gunicorn master and of the taskiq worker CLI. Text lines print control characters and bidirectional marks
escaped (`\n`, `\x1b`, `\u202e`) and indent tracebacks by two spaces: a line that starts
with a date is a record.

nginx writes one line per request (`infra/nginx/access_log.conf`): the client address, the
request id the application logs as well, the method and the path. The query string and the
Referer are left out, because links in mails carry their token there. The nginx error log has
a fixed format: when nginx refuses a probe or cannot reach the application it prints the whole request
line, the query string included, so treat that log as confidential.

`LOG_LEVEL` applies to the application's own loggers. Libraries, uvicorn and asyncio go
through the root logger, which never goes below INFO: at DEBUG they print task arguments
and message bodies. `httpx` starts at WARNING, because at INFO it prints whole URLs.

Retention is set by the `base` role (`/etc/systemd/journald.conf.d/60-size.conf`):
`base_journald_max_use` (2G) and `base_journald_max_retention` (30day), whichever comes
first. Every container line reaches journald through `docker.service` and shares its
rate limit, raised to `base_journald_rate_limit_burst` (50000) lines per 30 s from the
default 10000, which drops lines in a traceback storm. Size the cap from the real volume a week after launch: `journalctl
CONTAINER_NAME=<name> --since -1d | wc -c` per container, about four times that on
disk. `/etc/rsyslog.d/10-docker-containers.conf` keeps these lines out of
`/var/log/syslog`. Local development drops the driver
(`infra/docker-compose.override.yml`): Docker Desktop has no journald.

## Database & Redis Operations
- `make backup` — dumps the database to `backups/<UTC timestamp>.dump` with `pg_dump -Fc` (custom format, restorable with `pg_restore`). `backups/` is git-ignored; copy dumps off the server before it is rebuilt or recycled.
- `make restore f=backups/<file>.dump` — restores from a dump with `pg_restore --clean --if-exists`, which drops conflicting existing objects before recreating them. Run it against a stopped or otherwise quiesced app to avoid restoring under live writes.
- `make backup-info`, `make backup-now type=full|diff`, `make backup-verify`, `make backup-restore CONFIRM=1`, `make backup-bucket` — continuous backup and point-in-time recovery with pgBackRest; the runbook is [backups.md](backups.md). The logical dump above stays for copying one database around.
- `make psql` — opens an interactive `psql` shell inside the Postgres container, authenticated with the compose-provided `POSTGRES_USER`/`POSTGRES_DB`.
- `make redis-cli` — opens an interactive `redis-cli` shell inside the Redis container, authenticated with `REDIS_PASSWORD`.
- `make create-admin` — bootstraps the first admin account, or promotes an existing account to admin, via `scripts/app/create_admin.py`; see the *Bootstrap the first admin* section in [README.md](../../README.md) for the environment variables it reads.

## Dependencies (pip-tools)
- Source files: `infra/requirements/*.in` list direct dependencies (no pins by default).
- Lockfiles: `infra/requirements/*.txt` are generated by `pip-compile`.
- Update lockfiles: `make req-compile`
- Sync environment: `make req-sync-dev` / `make req-sync-prod`
- Add pins/ranges in `.in` only when needed (e.g. `fastapi>=0.110,<1`), then recompile.
- `make req-compile` runs inside `python:3.14-slim-trixie` with `linux/amd64` by default to match the production resolver context more closely.
- Override the platform when production differs, for example `make req-compile REQ_COMPILE_PLATFORM=linux/arm64`.

## Troubleshooting
- Ensure Docker/Compose are installed.
- `.env` must be filled (ports, DB/Redis credentials). `.env.test` used for local test runs `make test` / `make test-cov`.
- The integration suite (`make test-integration`) brings up its own throwaway PostgreSQL and Redis from `infra/docker-compose.test.yml` and overrides the connection settings itself — it needs Docker, but not a running dev stack.
- Use `make logs` or service-specific logs to inspect errors.
- If migrations fail, check Postgres health first; for `lock timeout` see the next section.

## A Migration That Hit a Lock Timeout
A migration waits at most 5 seconds for a table lock (`LOCK_TIMEOUT` in `migrations/env.py`).
While it waits behind a long transaction, for example a `pg_dump`, every later query on that
table waits behind it, so it gives up with `canceling statement due to lock timeout` instead.
The deploy stops and the previous containers keep serving.

Each migration commits on its own: the ones before the failed one stay applied and
`alembic_version` names the last of them. Nothing has to be undone.

1. Find what holds the table, the longest transaction first:

   ```sql
   SELECT pid, usename, state, now() - xact_start AS age, left(query, 80) AS query
   FROM pg_stat_activity WHERE xact_start IS NOT NULL ORDER BY xact_start;
   ```

2. Wait for it to end, or end it with `SELECT pg_terminate_backend(<pid>);`.
3. Run the deploy again (`make migrate` outside a deploy). It continues from the failed migration.

`CREATE INDEX CONCURRENTLY` waits for older transactions without blocking anyone. Give it no
limit, `op.execute("SET lock_timeout = 0")` before it and `op.execute("SET lock_timeout = '5s'")`
after it, both inside `op.get_context().autocommit_block()`: cut short, it leaves an `INVALID`
index that has to be dropped before the next try.

## Deployment Notes
- `infra/deploy/deploy.sh` is the single deploy path, run on the server: it validates `.env`, loads the resource profile `RESOURCE_PROFILE` names (see *Resource profiles*), tests the nginx configuration it ships in a throwaway container (`nginx -t` with the new mounts), brings up Postgres and Redis, applies migrations, then rolls the app, then `worker` and `scheduler`. Migrations run before any new code serves traffic, and a failed one aborts the deploy with the previous containers still up; so does a failed nginx test.
- The app rolls without a refused request. nginx proxies to the upstream in `infra/nginx/main.conf`, whose servers come from `/etc/nginx/upstream/app_upstream.inc`, on the `nginx-upstream` volume: written at nginx start by `infra/nginx/entrypoint.sh` (the `app` service name), and rewritten by the deploy, followed by `nginx -s reload`; once the reload is sent the deploy records the pin in `app_upstream.applied`, which the next deploy reads after an interrupted roll and the entrypoint restores when nginx restarts or is recreated, so nginx coming back mid-roll does not fall back to the service name; a recorded pin naming containers that no longer resolve (the stack went down and up), or a port other than `APP_BACKEND_PORT`, is dropped for the service name. The deploy pins nginx to the serving container by name (a healthy one; after an interrupted roll, the healthy one nginx is already pinned to, and any other container is stopped gracefully once the nginx workers still routing to it have finished; a deploy that finds nginx not running fails instead of rolling unrouted), starts a second one beside it (`up --no-recreate --scale app=2`), waits for that container's own healthcheck (by id, never the service's: the old one is healthy too), moves nginx onto it, waits until the nginx workers the reload retired have finished what they carry, then stops the old container - gunicorn stops accepting on SIGTERM and finishes what it serves within `--graceful-timeout` (30s), inside the compose `stop_grace_period` (35s) - and points nginx back at the service name. Docker's service name alone would not do: it resolves to every container of the service, one that is still booting or never turns healthy included. `resolve` on the upstream servers re-reads Docker's DNS every 5s, so an app container that restarts on a new address is followed without a reload. Changing `APP_BACKEND_PORT` is not a zero-downtime deploy: nginx is recreated on the new port while the serving app still listens on the old one, and requests get a 502 until the new container is healthy.
- A new app container that is not healthy within two minutes (or restarts, or turns `unhealthy`) is removed without having served a request and the previous one keeps serving; the deploy fails. `worker` and `scheduler` are recreated in place after the app - the scheduler must stay one instance, and tasks wait in Redis meanwhile. If they do not turn healthy, both go back to the last good version and the app rolls back to it the same zero-downtime way, even when the worker is unhealthy on that version too, so no two versions keep running together. A failed app roll does the same when an interrupted deploy had left the stack on another version. A first deploy has nothing to roll back to and just fails.
- The last good version is the tag `template-app-image:last-good`, moved only after a deploy succeeded as a whole, in both modes. It keeps the image on the server when a build takes its other tag away, and an interrupted or failed deploy never becomes the version to go back to. Until a first deploy has succeeded, the running image is tagged instead.
- A rollback never touches the database: the migrations stay applied and the previous code runs against the new schema. Every deploy ends with a `state:` block, a failed one included: the image and health of each `app`, `worker`, `scheduler` and `redis` container, a warning when the first three do not run one image, and the database revision with the one before the deploy. To undo a migration, decide on the data first, then run `alembic downgrade` with the image that has that migration.
- One deploy runs at a time, under a `flock` on the checkout directory. A second `deploy.sh` is refused at once. CD takes the lock before it moves the checkout, waits up to 15 minutes for a deploy started by hand, and hands the descriptor to `deploy.sh` in `DEPLOY_LOCK_FD`.
- A changed `infra/redis.conf` recreates Redis: compose does not look into a mounted file, so the deploy compares the file in the running container with the checkout. The file is tried first, in a throwaway container with the service's own command and an empty volume; one Redis does not start on fails the deploy with the running Redis untouched. The trial starts on an empty volume, so it cannot see a failure that depends on the data (a damaged AOF tail, a `maxmemory` below the data). It runs only when `redis.conf` differs, so a bad Redis command in a compose overlay or a new Redis image is not tried (CI starts Redis with the shipped profiles). Redis is away for a few seconds and reads its data back from the append-only file. Containers started by hand with `docker compose run` are left alone.
- After a success the deploy removes this application's `sha-` images and untagged builds older than a week, and no image of another project on the server.
- nginx is brought up to date before the app rolls, since the roll relies on it reading `app_upstream.inc`: it is recreated only when its service in `infra/docker-compose.yml` or in the resource profile's overlay changes (image, mounts, environment, limits), and that drops the connections it holds for a moment. A change to a file under `infra/nginx/` needs no recreation: the directory is mounted as `/etc/nginx/conf.d`, so the reload during the roll serves what the checkout holds. Never mount those files one by one - `git checkout` replaces a changed file with a new inode, a single-file bind mount keeps the old one, and the reload would serve the previous configuration while the `nginx -t` pre-check, in a fresh container, passed the new one.
- CD (prod) (`.github/workflows/prod_deploy.yml`, calling `_deploy.yml`) normally triggers automatically once CI (prod) succeeds on `main`. It also accepts a manual `workflow_dispatch` run (Actions tab → *CD (prod)* → *Run workflow*, or `gh workflow run prod_deploy.yml`) — the same `PROD_DEPLOY_ENABLED` gate and `deploy-production` concurrency group apply, so a manual run still queues behind an in-flight automatic one. Its optional `image_tag` input deploys a specific already-built image tag; left blank, it computes `sha-<12>` from the dispatched commit (`main` HEAD unless another ref is picked in the UI). `stage_deploy.yml` is the same reusable workflow bound to the `stage` branch and the `staging` environment; its ref selector also defaults to `main`, so a blank `image_tag` on a stage dispatch deploys `main` HEAD unless `stage` is picked.
- Two modes. `BUILD=1` (the default, `make deploy-prod`) builds the image on the server — the bootstrap path, before any registry exists. `BUILD=0` with `APP_IMAGE=ghcr.io/<owner>/<repo>:sha-<12>` (`make deploy-image APP_IMAGE=…`) pulls the image CI already built; this is what CD uses, so the production server never compiles.
- `APP_IMAGE` is the only knob: unset, every service falls back to the locally built `template-app-image:latest`, so `make run` and `make run-dev` behave exactly as before.
- The server pulls the private package with the deploy job's own workflow token (`packages: read`), logged in for the length of the deploy and logged out after it; no registry credential is stored on the server or in the environment. A manual `make deploy-image` on the server needs a `docker login ghcr.io` of its own first. Postgres is always built on the server — CD ships application code, never the database image.
- `infra/docker-compose.yml` is production-oriented and does not mount host source code into `app`, `worker`, or `scheduler`.
- It publishes Nginx publicly and Postgres/Redis on `127.0.0.1` only; the app stays internal to `app-network`. Any further host port follows the same rule: bind it to `127.0.0.1` (or restrict it via a `DOCKER-USER` firewall rule) — never the short `host:container` syntax, which binds `0.0.0.0` and bypasses UFW. See `docs/readme/security.md`.
- Source bind mounts remain only in `infra/docker-compose.override.yml` for local development.
- `infra/nginx/security_headers.inc` sets baseline security headers at the reverse-proxy layer, included by every server and every JSON error page, while the FastAPI app keeps the same headers as a fallback for direct app access and tests; `proxy.inc` hides the app's copies so a proxied response carries each once. The proxy body itself lives in `infra/nginx/proxy.inc`, shared with the TLS server so the two cannot drift apart. Dev serves the same `app.conf`, only on a different published port.
- The app server answers only for the names in its `server_name` (`localhost 127.0.0.1` out of the box). Every other Host lands on a `default_server` that closes the connection without an answer (444), and under TLS an unknown SNI name is refused during the handshake (`ssl_reject_handshake`). **Add the API's hostname to `server_name` before the first deploy**, and the host's IP address if anything calls it by IP - until then every request is dropped.
- The app does not redirect a path to its slash-twin (`redirect_slashes=False` in `src/main/web.py`): Starlette built that redirect from the Host header and lost the proxy's port, so a forged Host made it an open redirect. A route is served exactly as declared; `/live` answers 404 where `/live/` exists.
- TLS terminates at Nginx: replace the content of `infra/nginx/app.conf` with `infra/nginx/tls.conf.example`, put the certificate under `infra/nginx/certs/` (git-ignored) and set the real hostname. It redirects plain http to https and leaves the ACME challenge path reachable.
- `Strict-Transport-Security` comes from the application, not from Nginx — one header, one source. It is only appropriate once clients actually reach the site over HTTPS end to end.
- `infra/ansible` provisions the host: users, key-only SSH, Docker, UFW plus a fail-closed `DOCKER-USER` chain installed as a systemd unit, the application checkout. See `infra/ansible/README.md`.
- `client_max_body_size 20m` is the current default, kept in sync with `S3_MAX_UPLOAD_SIZE_BYTES`. Change both together if the project needs larger uploads. It is the limit for uploads only: the application refuses any other body over 1 MiB (`src/core/body_limit.py`). Nginx answers some errors itself - 400 (a malformed request line such as `/%00`, oversized headers), 405 (a method outside GET, HEAD, POST, PUT, PATCH, DELETE, OPTIONS, TRACE included), 413, 414, 421, 429 (its flood limits, see [security.md](security.md#nginx-hardening)), 502 and 504 - so `error_pages.inc` rewrites those into the same `{"code", "message"}` JSON the app returns. Every server includes it, the default ones too: a request line nginx cannot parse is refused before the Host is read, by the default server.
- Probes: `/live/` has no dependencies and is what the `app` container healthcheck polls. Plain Compose never restarts a container on a failed healthcheck — what an `unhealthy` app used to cost was `depends_on: service_healthy`, which kept nginx from starting, plus a misleading `docker ps`; under an orchestrator or an autoheal sidecar it costs the container. `/ready/` returns 503 while Postgres is unreachable or the connection pool cannot hand out a connection within two seconds — the gate to put in front of a load balancer. `/health/` is the detailed report for monitoring and always answers 200, with `"status": "degraded"` and a per-dependency breakdown, precisely so the body survives the outage it describes. `/live/` is public; nginx serves `/ready/` and `/health/` only to loopback and private networks (`infra/nginx/proxy.inc`) and answers everyone else the JSON 404 of a missing route, since each call costs a Postgres query and a Redis ping and logs a warning per call during an outage. The `app-network` gateways are denied even though they are private: Docker forwards published-port connections it proxies from there. None of them reports to Sentry: they run on a timer, and a single outage would file one event per poll.
- Liveness independence covers a running process, not a restarting one: `verify_redis_client` (`src/core/redis/lifecycle.py`) pings Redis at startup and raises, so a container restarted during a Redis outage never reaches `/live/` at all.
- `worker` has no HTTP surface. taskiq restarts a crashed process for ever, so the container stays up even when no process survives its start; its healthcheck (`python -m taskiq_worker.worker_heartbeat`) therefore asserts a heartbeat of every one of the `WORKER_PROCESSES` processes. A process touches a file in `/dev/shm` every 5 seconds from its event loop, first after 15 seconds of listening, and a heartbeat older than 30 seconds is stale. So a crash loop, one process that keeps dying and a blocked event loop all turn the container `unhealthy`, about two minutes after the start or the block, and a deploy rolls back. The file, unlike a Redis key, does not depend on Redis: a listening process that loses Redis keeps running, tries again every second and stays `healthy` however long the outage lasts, so `healthy` means the processes are alive, not that tasks are being taken - look at the `redis` healthcheck and the `[worker] Redis is degraded` Sentry report for that. A process that starts while Redis is away exits and is restarted until it answers, which does turn the container `unhealthy`. `WORKER_PROCESSES` below 1 is `unhealthy` too. A process that survives longer than 15 seconds before each crash still looks alive. The `scheduler` check (`python -m taskiq_worker.heartbeat`) asserts the heartbeat its schedule loop writes to Redis once a minute.
