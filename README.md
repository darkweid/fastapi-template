# FastAPI Template

![CI](https://github.com/darkweid/fastapi-template/actions/workflows/prod_ci.yml/badge.svg?branch=main)
![Ansible](https://github.com/darkweid/fastapi-template/actions/workflows/ansible.yml/badge.svg?branch=main)
![Ansible targets](https://img.shields.io/badge/Ansible-Ubuntu%2024.04%20%7C%2026.04-EE0000?logo=ansible&logoColor=white)
![Coverage](https://coveralls.io/repos/github/darkweid/fastapi-template/badge.svg?branch=main)
![Python](https://img.shields.io/badge/python-3.14-blue)
![Mypy](https://img.shields.io/badge/mypy-strict-success)
![License](https://img.shields.io/github/license/darkweid/fastapi-template)

A starting point for a backend on FastAPI, PostgreSQL and Redis: one application split into
domain modules, with accounts, background tasks, tests, CI and a deploy to your own server
already working. You rename it, copy the sample module and write your own.

## What is included

- Accounts: registration, email verification, sign-in, password reset, roles. Sessions live
  in Redis, and refresh tokens rotate with reuse detection.
- Data: async SQLAlchemy with repositories and a unit of work, Alembic migrations, list
  endpoints with search, sorting and paging, an append-only event log.
- Background work: taskiq worker and scheduler over Redis Streams, a transactional outbox,
  delayed retries, mail from templates.
- Protection: rate limits, request body limits, CSRF, security headers, response caching
  with ETag.
- Adapters: S3 storage (off by default) and an HTTP client for third-party APIs.
- Operations: Docker Compose, Nginx, deploys without downtime, point-in-time backups, logs
  with a request id, Sentry, and Ansible for a bare Ubuntu server.
- Checks: strict mypy, ruff, black, bandit, pytest with a unit suite that needs no Docker.

## The first hour

You need Docker with Compose v2, Python 3.14, `git` and `make`. The application runs in
Docker; Python on your machine is for the tests and the hooks.

1. Clone your fork and rename it, before anything runs. This also writes `.env` with
   generated secrets.

   ```bash
   git clone <your repository> myapp && cd myapp
   make init-project NAME=myapp TITLE="My API"
   git diff
   git commit -am "chore: name the project"
   ```

   Add `SUBNET=10.20.30.0/24` if another fork runs on the same machine. What is renamed, and
   what to do if the stack has already run:
   [bootstrap.md](docs/readme/bootstrap.md#1-rename-the-template).

2. Install the tools and check the clone. The tests need no Docker and pass on a fresh
   clone.

   ```bash
   python3.14 -m venv .venv
   source .venv/bin/activate
   python -m pip install --upgrade pip pip-tools
   make req-sync-dev
   pre-commit install
   make test
   ```

3. Start the stack and create the tables. Without the second command every request that
   touches the database fails with `relation "users" does not exist`.

   ```bash
   make run-dev
   make migrate
   curl localhost:8000/live/
   ```

4. Create the first admin. No mail server is needed for it, unlike registration.

   ```bash
   ADMIN_EMAIL=admin@example.com ADMIN_PASSWORD='StrongPass1!' make create-admin
   ```

   Open http://localhost:8000/docs. The browser asks for `DOCS_USERNAME` and
   `DOCS_PASSWORD` from `.env`; to open the page without them, set
   `DEBUG=true` there and run `make run-dev` again. Sign in with `POST /v1/users/auth/login`.

5. Add your first module: [new-module.md](docs/readme/new-module.md) copies the sample
   `src/note`, wires the copy in, and deletes the sample when you no longer need it.

After that, [bootstrap.md](docs/readme/bootstrap.md) covers the settings to fill in, GitHub
and the first deploy.

## What a client must know

- Every error is `{"code": "...", "message": "..."}`. Build on `code`: it is stable, and
  `message` is for developers. [All error answers](docs/readme/client-contract.md#error-responses)
- The access token travels in the `Authorization` header. The refresh token is an httponly
  cookie, and refreshing needs the `X-CSRF-Token` header; a native client asks for the token
  in the body instead. [Signing in and refreshing](docs/readme/client-contract.md#signing-in-and-refreshing)
- Mails link to two pages of your front end, which call the API with the token.
  [What the pages do](docs/readme/client-contract.md#pages-the-mails-link-to)
- A JSON body is at most 1 MiB. Rate limits answer 429 with `retry_after`; sign-in allows 5
  attempts a minute per IP address. [Limits](docs/readme/security.md#rate-limiting)

## Daily commands

`make` without a target lists every command.

| Command | What it does |
| --- | --- |
| `make run-dev` / `make down` | Start the dev stack with autoreload / stop it |
| `make logs s=app` | Follow one service; without `s`, all of them |
| `make migration m="add projects"` | Write a migration from the models |
| `make migrate` | Apply the migrations; also after you pull new ones |
| `make lint` | Run every hook: formatters, ruff, mypy, bandit |
| `make test` | Run the unit tests; `n=auto` runs them in parallel |
| `make test-integration` | Run the tests that need PostgreSQL and Redis, in throwaway containers |
| `make psql` / `make redis-cli` | Open a shell in the database / Redis |
| `make req-compile` / `make req-sync-dev` | After an edit of `infra/requirements/*.in`: lock / install |

One test file: `TESTING=true pytest tests/unit/src/<module>/test_<name>.py`.

## Ports of the dev stack

| Address | What answers |
| --- | --- |
| http://localhost:8000 | The API through Nginx, as on a server |
| http://localhost:8001 | The application itself, with `/ready/` and `/health/` |
| `127.0.0.1:5432` | PostgreSQL; `POSTGRES_HOST_PORT` in `.env` moves it |
| `127.0.0.1:6379` | Redis; `REDIS_HOST_PORT` in `.env` moves it |

A server publishes only Nginx, on 80 and 443:
[Services and ports](docs/readme/infra.md#services-and-ports).

## Documentation

| Read | When you |
| --- | --- |
| [bootstrap.md](docs/readme/bootstrap.md) | set up a fork: names, settings, GitHub, first deploy |
| [new-module.md](docs/readme/new-module.md) | add a domain module |
| [architecture.md](docs/readme/architecture.md) | want to know where code goes and which path a request takes |
| [client-contract.md](docs/readme/client-contract.md) | write the front end or a mobile client |
| [auth-realms.md](docs/readme/auth-realms.md) | add a second class of account, such as staff |
| [event-log.md](docs/readme/event-log.md) | record or read who did what |
| [http-client.md](docs/readme/http-client.md) | call a third-party API |
| [TEST_GUIDE.md](tests/TEST_GUIDE.md) | write or debug tests |
| [contributing.md](docs/readme/contributing.md) | open a pull request, or change CI, CD or releases |
| [infra.md](docs/readme/infra.md) | operate the stack: sizing, logs, deploys, Redis, dependencies |
| [infra/ansible/README.md](infra/ansible/README.md) | prepare a server |
| [backups.md](docs/readme/backups.md) | turn on backups, or restore one |
| [security.md](docs/readme/security.md) | need the reason behind a protection |
