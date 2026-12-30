# Bootstrap: From Clone to First Deploy

What is done once on a fresh fork. The commands of the first hour are in the
[README](../../README.md#the-first-hour); this page explains them and goes on to the
first deploy.

Order matters in two places. Rename before the first `make run`, or you inherit a set of
volumes named after this template. Commit the nginx changes of section 6 before the
server clones the repository.

The application runs only in Docker. The local virtualenv is for the hooks, the tests,
`pip-tools` and the occasional script.

## 1. Rename the template

The compose project name, every container name, every image tag, all three
volume names and the network's Docker name carry `template-` /
`fastapi-template` / `app-network`. Two stacks forked from this template on one
machine collide on all of them.

If the stack has already run once, tear it down **before** renaming. `make down`
resolves the project name from `infra/docker-compose.yml`, so after the rename it
addresses a project that never existed while the old containers keep running and
keep holding the old volumes:

```bash
make down
```

Pick a slug and run, once, on the fresh fork:

```bash
make init-project NAME=myapp                       # rename only
make init-project NAME=myapp TITLE="My API" SUBNET=10.20.30.0/24 DRY_RUN=1   # preview
```

`NAME` is 2-30 lowercase letters, digits and single inner hyphens, starting with
a letter, and may not contain `template`. The command edits exactly the places
below, refuses to run when any of them has uncommitted changes, and refuses a
second run (`infra/docker-compose.yml` no longer names `fastapi-template`). It
needs only `python3` and `git`, not the virtualenv, and it never runs Docker. `DRY_RUN=1` prints the files it would edit and touches nothing.
`TITLE` sets `PROJECT_NAME` (the Swagger/OpenAPI title) in `.env.example` and in
the `.env` it creates; it may not be blank or hold `"`, `\`, `$`, a backtick or
a non-printable character. Every file is written whole through a rename and
`infra/docker-compose.yml` goes last, so a run that fails midway leaves the
project name in place: `git checkout --` the files it names and run it again.

| What | Where | Becomes |
| --- | --- | --- |
| Compose project name `fastapi-template` | `infra/docker-compose.yml` | `myapp` |
| Container names `template-worker`, `-scheduler`, `-nginx`, `-postgres`, `-redis`, `-app-builder` (the app has none: a deploy runs two of it side by side, named after the compose project) | `infra/docker-compose.yml` | `myapp-*` |
| Prod image tag `template-app-image:latest` | `infra/docker-compose.yml` (the `APP_IMAGE` fallback, 4 services), `infra/deploy/deploy.sh` | `myapp-app-image:latest` |
| Dev image tag `template-app-dev-image:latest` | `infra/docker-compose.override.yml` | `myapp-app-dev-image:latest` |
| Postgres image tag `template-postgres:19` | `infra/docker-compose.yml` | `myapp-postgres:19` |
| Test Postgres tag `template-postgres-test:19` | `infra/docker-compose.test.yml` | `myapp-postgres-test:19` |
| Volume names `template-postgres-data`, `template-redis-data`, `template-nginx-upstream` | `infra/docker-compose.yml` | `myapp-postgres-data`, `myapp-redis-data`, `myapp-nginx-upstream` |
| Integration-suite project prefix `template-test-$$` | `Makefile` | `myapp-test-$$` |
| Names of locally built images that Dependabot skips, `template-*` | `.github/dependabot.yml` | `myapp-*` |
| Docker network name `app-network` (the compose key stays `app-network`) | `infra/docker-compose.yml` | `myapp-network` |
| IPv6 subnet, gateway and `ip_range`, the default `TRUST_PROXY_HOSTS`, the gateway `deny` | `infra/docker-compose.yml`, `src/main/config.py`, `.env.example`, `infra/nginx/proxy.inc` | a private `/64` derived from `NAME`, its `::1`, its upper `/65` |
| With `SUBNET`: the IPv4 subnet, gateway and `ip_range`, the default `TRUST_PROXY_HOSTS`, the gateway `deny` | `infra/docker-compose.yml`, `src/main/config.py`, `.env.example`, `infra/nginx/proxy.inc` | the new `/24`, its `.1`, its upper `/25` |

The network's Docker name always changes, so two forks on one host never share
a bridge, and its IPv6 subnet follows `NAME`. The IPv4 subnet moves only with
`SUBNET`: two forks on one host also need
distinct subnets, and `SUBNET` must be a private `/24` outside `172.17.0.0/16`
(docker0). Pick it clear of Docker's default address pools (`172.17.0.0/16`
through `172.31.0.0/16`, `192.168.0.0/16`) and of every LAN or VPN the host
joins, or networks Docker creates later and those routes collide with it.

**Volumes are the one irreversible bit.** The names are pinned explicitly, so
renaming after the stack has run once points the new names at fresh, empty
volumes while the old data sits in `template-postgres-data` untouched.

If you renamed first and the old stack is still up, address it by its original
project name — the `-p` flag overrides the `name:` inside the compose file —
then remove the old network, which still holds the subnet (the next `make run`
otherwise fails with `Pool overlaps with other one on this address space`), and
drop the volumes, assuming nothing in them is worth keeping:

```bash
docker compose -p fastapi-template -f infra/docker-compose.yml down
docker network rm app-network
docker volume rm template-postgres-data template-redis-data template-nginx-upstream
```

When it creates `.env`, the command lists the values the
[deploy gate](#what-the-deploy-gate-refuses) would still refuse in it. A `.env` that
already existed is left alone; the command prints the lines it needs instead
(`JWT_ISSUER`, `JWT_AUDIENCE`, `TRUST_PROXY_HOSTS`, and `PROJECT_NAME` when `TITLE` is
given). Then it lists what is left by hand:

- If a stack of this checkout ever ran: the cleanup above.
- README badges point at `darkweid/fastapi-template` — swap the owner/repo or
  delete them. The Coveralls badge also needs the repository
  enabled at coveralls.io before it resolves.
- `LICENSE` — replace the copyright holder, or delete the file for a private
  project.
- `author: fastapi-template` in `infra/ansible/roles/*/meta/main.yml`.
- Review the diff (`git diff`) and commit it.

## 2. Fill `.env`

`make init-project` creates `.env` from `.env.example` if there is none, with the four
signing secrets and the Postgres, Redis and docs passwords generated. Without the
command: `cp .env.example .env` and set the values below.

A placeholder left in place boots fine locally and blocks the first deploy: every one in
`.env.example` carries the marker `-not-real`, which the
[deploy gate](#what-the-deploy-gate-refuses) looks for.

### Signing secrets

Four values, each at least 32 characters, and all four different:

- `JWT_USER_SECRET_KEY`
- `JWT_USER_VERIFY_SECRET_KEY`
- `JWT_USER_RESET_PASSWORD_SECRET_KEY`
- `CSRF_SECRET_KEY`

Sharing one would let a value minted for one purpose pass the check of another.
`JWTConfig.reject_shared_secrets` refuses to start when two of the three JWT keys
match, but it walks `JWTConfig`'s own fields only: `CSRF_SECRET_KEY` belongs to
`CookieConfig` and nothing compares it against them. That fourth one is on you.

`make init-project` generates them this way; by hand, generate four distinct
values and paste them over the placeholders:

```bash
for key in JWT_USER_SECRET_KEY JWT_USER_VERIFY_SECRET_KEY \
           JWT_USER_RESET_PASSWORD_SECRET_KEY CSRF_SECRET_KEY; do
  printf '%s=%s\n' "$key" "$(python3 -c 'import secrets; print(secrets.token_urlsafe(48))')"
done
```

Every realm you add later brings its own secret fields, and the same rule
applies to them — see [auth-realms.md](auth-realms.md).

### Token issuer and audience

`JWT_ISSUER` and `JWT_AUDIENCE` name this product inside every token it signs,
and verification refuses a token naming another one. `make init-project` sets
both to the project name; set them once, before the first user signs in:
changing either later signs every session out and voids every emailed link.

### Other credentials

`make init-project` fills `POSTGRES_PASSWORD`, `REDIS_PASSWORD` and
`DOCS_PASSWORD`; the rest are yours. Compose expands `$name` in `.env`, so
`pa$word1` would arrive as `pa`: put a value with a `$` in single quotes.

- `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB`
- `REDIS_PASSWORD` — no whitespace and none of ``" ' ` \ ; & | < > ( )``: it stands in the
  command line of the redis service, which compose splits there.
- `EMAIL_SERVER` / `EMAIL_PORT` / `EMAIL_USER` / `EMAIL_PASSWORD` / `EMAIL_FROM_NAME`
- `DOCS_PASSWORD` — 32 characters minimum and **ASCII only**; HTTP Basic reaches
  FastAPI as ASCII, so a non-ASCII password locks the operator out with a bare
  401. Leaving `DOCS_USERNAME` and `DOCS_PASSWORD` both blank publishes no docs
  at all outside `DEBUG`; setting one without the other fails startup. With
  `DEBUG=true` the docs are open. The three routes (`/docs`, `/redoc`,
  `/openapi.json`) are rate limited, since Basic auth has no lockout of its own.

### Values that describe your project

- `PUBLIC_BASE_URL` — the **frontend** origin. Email verification and password
  reset links are built from it, never from the request host.
- `EMAIL_VERIFY_PATH` (`/verify-email`), `PASSWORD_RESET_PATH` (`/reset-password`) —
  the frontend pages those links point at. What each page does:
  [client-contract.md](client-contract.md#pages-the-mails-link-to).
- `EMAIL_FROM_ADDRESS` — the sender of every mail. Blank means `EMAIL_USER`; set
  it when the SMTP login is not an address (SendGrid, Amazon SES).
- `EMAIL_LOGO_URL` — the logo above every mail, as an absolute URL a mail client
  can load. Blank sends mail without a logo. The team and service names are in
  `src/core/email_service/templates/base.html`.
- `CORS_ALLOWED_ORIGINS` — JSON list of origins as a browser sends them:
  `https://app.example.com`, in lowercase, no path, no trailing slash, no default
  port. Any other spelling, which would allow nobody, fails startup.
- `TRUST_PROXY_HOSTS` — the real proxy hops. `*` is rejected at startup, as is
  any range wider than `/8` (IPv4) or `/32` (IPv6), `0.0.0.0/0` included, a host
  name, and an IPv4 address written as IPv6 (`::ffff:10.0.0.1`). The
  default trusts loopback, `172.30.0.128/25` and `fd2b:584c:9394:0:8000::/65`, the
  ranges compose assigns on `app-network` (pinned in `infra/docker-compose.yml`),
  where nginx sits. The network's gateways, `172.30.0.1` and `fd2b:584c:9394::1`,
  stay outside them: Docker forwards published-port connections it proxies from
  there. These are the defaults: `make init-project` moves the IPv6 values, and with
  `SUBNET=` the `172.30.0.x` ones become that `/24`'s `.1` and upper `/25`.
  Behind a CDN or a load balancer, name its ranges to nginx instead
  ([security.md](security.md#nginx-hardening)).
- `DEBUG=false`, `TESTING=false`, `VALIDATE_CERTS=true`, `COOKIE_SECURE=true`
  outside local development.
- `LOG_LEVEL`, `LOG_JSON` — read from the process environment, which compose fills from
  `.env`; a bare local run without them gets `INFO` and `false`.
- `S3_ENABLED` is `false` by default. Turn it on and fill `S3_BUCKET_NAME`,
  `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_REGION_NAME` only if the
  project stores files; while it is off those credentials are ignored.
- `SENTRY_ENABLED`, `SENTRY_DSN`, `SENTRY_ENV` — Sentry is a no-op under
  `DEBUG` / `TESTING` regardless.

- `RESOURCE_PROFILE` — empty locally; on a server, the profile sized for the box
  ([infra.md](infra.md#resource-profiles)).

`.env.test` ships filled and is picked up whenever `TESTING=true`. Leave it
alone unless you change the test stack itself.

### Auth cookies

A browser client gets the refresh token as an httponly cookie, protected by a CSRF token
([REFRESH_TOKEN_IMPLEMENTATION.md](../src/user/auth/REFRESH_TOKEN_IMPLEMENTATION.md)).

- `CSRF_SECRET_KEY` — required. Changing it invalidates every CSRF token at once.
- `COOKIE_SECURE` (`true`) — `false` only for local development over plain http where the
  client refuses a `Secure` cookie. `.env.test` sets it, because the test client does.
- `COOKIE_DOMAIN` (blank) — set it only to share the cookies across subdomains.
- `COOKIE_SAMESITE` (`lax`) — `none` for a front end on another site. It needs two more
  settings:
  - `COOKIE_SECURE=true`: browsers silently discard a `SameSite=None` cookie that is not
    `Secure`, so the app refuses to start on that pair.
  - The front-end origins listed in `CORS_ALLOWED_ORIGINS`. `["*"]` with
    `CORS_ALLOWED_CREDENTIALS=true` would echo back any origin that asks, and the app
    refuses to start on it. If you narrow `CORS_ALLOWED_HEADERS`, keep `X-CSRF-Token` and
    `X-Token-Transport` in it.

  The CSRF check is what protects the refresh route under `none`. A sibling subdomain that
  plants cookies of its own is outside what it covers.

### What the deploy gate refuses

`infra/deploy/deploy.sh` runs `scripts/ops/check_env.py` before anything else. It refuses
a `.env` with:

- a key of `.env.example` missing, blank keys included (the S3 credentials count only
  while S3 is on). So a key added to `.env.example`
  is written into every deployed `.env` before the change that adds it is merged;
- a value that still holds a `-not-real` placeholder, or a secret equal to the example;
- `fastapi-template` in `JWT_ISSUER` or `JWT_AUDIENCE`;
- the example `EMAIL_USER` (in `EMAIL_FROM_ADDRESS` too) or `EMAIL_FROM_NAME`, or a sender
  that is not an address;
- `PUBLIC_BASE_URL` or a CORS origin on localhost, or an origin or proxy range the app
  would refuse at startup;
- `DEBUG=true`, `TESTING=true`, `VALIDATE_CERTS=false` or `COOKIE_SECURE=false`;
- `EMAIL_USE_TLS` and `EMAIL_STARTTLS` with the same value;
- `S3_VERIFY_SSL=false` while S3 is on, or Sentry on without a DSN;
- a `*_TOKEN_EXPIRE_MINUTES` that is not a positive whole number, or an
  `ACCESS_TOKEN_EXPIRE_MINUTES` above `REFRESH_TOKEN_EXPIRE_MINUTES`;
- a blank Postgres or Redis password, a Redis password with one of the characters above,
  or an empty `RESOURCE_PROFILE`;
- a value compose reads differently: a bare `$`, an unclosed quote, a comment in place of
  the value.

With `BACKUP_ENABLED=true` it checks `.env.backup` as well ([backups.md](backups.md)).

## 3. Create the first admin

`make create-admin` runs `scripts/app/create_admin.py` inside the app container, after
the migrations. It creates an admin account that is active and verified.

| Variable | Default |
| --- | --- |
| `ADMIN_EMAIL`, `ADMIN_PASSWORD` | required; the password follows the registration rules |
| `ADMIN_FIRST_NAME`, `ADMIN_LAST_NAME` | `Admin`, `User` |
| `ADMIN_USERNAME` | the part of `ADMIN_EMAIL` before the `@` |
| `ADMIN_PHONE` | `+10000000000` |

- An account with that address that is not an admin is promoted: active, verified, its
  password replaced by `ADMIN_PASSWORD`, its sessions and mailed links ended. Anyone may
  have registered the address before you, so its old password is not kept.
- An account that is already an admin is left unchanged, password included, and the
  script says so.
- Each grant is recorded as `user.role_granted` in the event log.
- Exit code 2: a required variable is missing or a value fails validation. The profile of
  a new account follows the registration rules, so set `ADMIN_USERNAME` when the part
  before the `@` is shorter than 4 characters or holds a `+`. The password is never
  printed.
- Exit code 1: another account holds the username (compared without case), or the address
  was registered during the run. Set another `ADMIN_USERNAME`, or run it again.

## 4. Make it your project

- Your first module: [new-module.md](new-module.md), from the copy of `src/note` to
  deleting the sample.
- A second class of principal (staff, a partner API): [auth-realms.md](auth-realms.md).
- A new setting goes into its section of `src/main/config.py` and into `.env.example` in
  the same commit.
- `src/system` holds the probes the healthcheck and a load balancer rely on. Leave it in
  place.
- How the code is laid out and which path a request takes:
  [architecture.md](architecture.md).

## 5. GitHub: CI now, CD when you are ready

CI needs no setup: it builds and pushes the image with the automatic `GITHUB_TOKEN`. CD
stays off until you set `PROD_DEPLOY_ENABLED`. Before that, follow
[contributing.md](contributing.md):

1. [Protect `main` and the `production` environment](contributing.md#required-checks-and-branch-rules).
2. When the server exists, fill [the variables and secrets of CD](contributing.md#variables-and-secrets).

A project without a staging server deletes `stage_ci.yml` and `stage_deploy.yml`.

## 6. First deploy

These steps are for a VPS. On Kubernetes or a PaaS, deploy the image CI pushes with your
platform's tooling and
[delete `infra/ansible`](../../infra/ansible/README.md#not-on-a-vps).

The server clones the repository once and the first deploy runs from that clone, so push
the changes of steps 1 and 2 before step 3.

1. Put the API's hostname into `server_name` in `infra/nginx/app.conf` (and in
   `tls.conf.example`, in place of `api.example.com`). The default server drops
   every request for a name it does not list, so a server reached by a name missing
   from there answers nothing at all.
2. Terminate TLS at Nginx. The header of `infra/nginx/tls.conf.example` carries
   the exact steps, and swapping the config file is only the first of them: the
   server block reads `/etc/nginx/certs/fullchain.pem`, and the `nginx` service
   currently mounts the configuration directory only. Replace the content of
   `app.conf` with `tls.conf.example` (the whole `infra/nginx` directory is
   nginx's `conf.d`, so a second server file beside `app.conf` would clash with
   it), and add the mounts those paths need:

   ```yaml
   - ./nginx/certs:/etc/nginx/certs:ro
   - certbot-webroot:/var/www/certbot:ro
   ```

   The second one belongs to the ACME challenge location; keep it only if you
   renew through certbot, and declare `certbot-webroot` under `volumes:` in the
   same file. Commit and push both changes.
3. Provision the server: [Set up an environment](../../infra/ansible/README.md#set-up-an-environment)
   and [First run](../../infra/ansible/README.md#first-run) in `infra/ansible/README.md`.
   They end with `.env` on the server and the CD values in the GitHub environment.
4. Before the deploy at the end of that list, copy the certificate and key into
   `/srv/<app_name>/infra/nginx/certs/` on the server (git-ignored, so the clone has
   none), owned by `deploy`. Without them Nginx cannot start and the first deploy fails
   at the last step.
5. Run the first deploy as that list shows. It builds the image on the server, because no
   registry image exists yet. After it, CD pulls the image CI built.

What a deploy does, step by step, and how it rolls back: [infra.md](infra.md#deployment-notes).
The threat model and the host hardening: [security.md](security.md).

## Checklist

```
[ ] make init-project NAME=... (SUBNET=... if several forks share a host), diff committed
[ ] PROJECT_NAME, VERSION, README badges, LICENSE
[ ] four signing secrets: 32+ chars, all different
[ ] PUBLIC_BASE_URL, CORS_ALLOWED_ORIGINS, SMTP, cookie settings
[ ] make lint and make test pass
[ ] first module works, src/note deleted
[ ] branch rules and the production environment set up in GitHub
[ ] API hostname in nginx server_name and TLS config pushed
[ ] server provisioned, .env with RESOURCE_PROFILE and certificates in place
[ ] first deploy done, PROD_DEPLOY_ENABLED=true
```
