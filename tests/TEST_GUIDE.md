# TEST GUIDE

How tests are written and run in this project: where a test goes, what it may touch, which fixtures exist.

## 1) Goal and boundaries

- Test behavior and contracts, not internal implementation details.
- One test - one scenario.
- Tests should be deterministic, isolated, and easy to read.
- Do not duplicate business logic inside tests.
- For unit and API integration tests in this template, avoid real external systems (network, Redis, S3, DB). The exceptions are `tests/integration/`, which reaches a real database, and the real half of `tests/contract/redis/`, which reaches a real Redis - see section 6.

## 2) Before writing a test

1. Choose the kind:
   - unit: a use case, service or helper on fakes;
   - API: a route through the test client, on fakes;
   - integration or contract: only what a fake cannot answer (section 6).
2. List the scenarios: the happy path, the refusals (validation, not found, forbidden) and the edges (empty values, boundaries, a repeated call).
3. Look for a fixture, fake or factory that already does the setup (section 5).
4. Decide which side effects each scenario checks: calls to dependencies, commit or rollback, changed state.

## 3) Structure and naming

- Application code from `src/` should be tested under `tests/unit/src/` with a mirrored path.
- `tests/unit/src/note/` and `tests/integration/src/note/` are the reference suites for a
  new domain module, as `src/note/` is for the code: CRUD, ownership and list queries.
- Tests of `src/core` do not import `src/note`: a project deletes that module, and they
  have to keep running. CI removes it and collects the rest.
- Tests that need a live PostgreSQL live under `tests/integration/src/` with the same mirrored path; see section 6 for what qualifies. Redis script contracts live under `tests/contract/redis/`.
- Non-application test tooling and infrastructure checks should live under `tests/unit/` outside `src/`.
- File names: `test_<feature>.py`.
- Test names: `test_<scenario>_<expected_result>`.
- Async tests need no marker: `pytest.ini` sets `asyncio_mode = auto`, so a bare
  `async def test_...` runs as-is. Integration modules still declare
  `pytestmark = pytest.mark.asyncio(loop_scope="session")` - for the loop scope,
  not to enable async (see section 6).
- Do not pack too many scenarios into one test.

## 4) Test design rules

- Arrange, act, assert, in that order. One scenario per test; several assertions are fine when they check one outcome.
- Assert what a caller can observe: the return value, the raised exception, calls to dependencies, stored state. Avoid exact log text and other incidental details.
- In unit tests, replace external systems and I/O with fakes. In API tests, use the test client and dependency overrides.
- Most tests need no docstring: the name says what is tested. Write one when the test pins a business rule, a scenario that is not obvious, or a refusal with side effects, and say what the name cannot:

  ```text
  """
  Given: the session has rotated on to another refresh token.
  When: refresh token rotation is executed with the rotated-out jti.
  Then: the token's session is invalidated and UnauthorizedException is raised.
  """
  ```

  `Given` is the domain situation and leaves the mocks out, `When` is one action, `Then` is an observable outcome. A docstring that fits any test ("the expected result is returned") is deleted.

## 5) What to use from template test infrastructure

Core fixtures live in `tests/conftest.py`.

- `app` - FastAPI application
- `async_client` - httpx2 AsyncClient for `app`
- `dependency_overrides` - safe setup/reset for DI overrides
- `settings` - test `Config` from `get_settings` (used by app overrides)
- `fake_redis` - in-memory Redis
- `fake_s3` - in-memory S3
- `mock_mailer` / `email_service` - test mailer
- `email_dispatcher` - AsyncMock dispatcher behind `email_service`
- `cache` (autouse) - in-memory cache installed for every test
- `fake_session` - fake async DB session
- `fake_uow` - fake UnitOfWork; like the real one it serves one transaction, and any use
  after its commit or rollback raises (bind the repository mock before the call)
- `app_with_fakes` - app with overridden dependencies; every request gets `fake_uow.fresh()`,
  a new unit over the same session, repositories and `published` list
- `async_client_with_fakes` - client bound to `app_with_fakes`

Also available:
- `tests/fakes/` - in-memory/fake implementations; a test that needs users takes
  `FakeUsersRepository` (section 7)
- `tests/factories/` - test data factories
- `tests/helpers/` - helpers for overrides, request building, limiter utilities, log capture (`capture_logger`, since project loggers do not propagate to `caplog`), forced interleavings
  (`races.py`), statement counting (`sql.py`) and a server for `infra/deploy/deploy.sh`
  (`deploy_box.py`: the real script, `fake_docker.py` in place of Docker)

Current application test layout:
- `tests/unit/src/core/...`
- `tests/unit/src/event_log/...`
- `tests/unit/src/main/...`
- `tests/unit/src/note/...`
- `tests/unit/src/system/...`
- `tests/unit/src/user/...`
- `tests/integration/src/...` (real PostgreSQL, section 6)
- `tests/contract/redis/...` (Lua scripts on the fake and a real Redis, section 6)

## 6) Integration suite (real PostgreSQL and Redis)

`tests/integration/` is the only place that talks to a live database. It covers the SQL
boundary - behaviour that belongs to PostgreSQL rather than to the Python around it, and
that a fake can therefore only pretend to have:

- the Alembic chain applying to an empty database and reversing to base, and models not
  drifting from migrations;
- transactional semantics: what a commit makes durable, what a rollback discards, and the
  UoW commit guard on a session where a stray COMMIT would be irreversible;
- advisory locks, where a second connection contending for the key is the whole point;
- the SQL `ListQuery` builds - `ilike` search, soft-delete filtering, and the primary-key
  tiebreaker that keeps limit/offset pages disjoint over a non-unique sort column;
- the transactional outbox, whose guarantee is that the row shares the caller's transaction.

Everything else stays a unit test. If a fake session can answer the question, the question
does not belong here: this suite needs Docker, so every test added to it is one the default
`make test` cannot run.

Running it: `make test-integration` starts a throwaway PostgreSQL and Redis
(`infra/docker-compose.test.yml` - its own compose project, ephemeral host ports and no
volumes, so it never touches the dev stack), applies the migrations and runs the suite.
`make test-all` runs unit then integration. CI runs it as the `integration-tests` job.

Fixtures in `tests/integration/conftest.py`:

- `migrated_database` - `alembic upgrade head`, once per session
- `integration_engine` - session-scoped `AsyncEngine` against the test database
- `db_session` - per-test session, rolled back afterwards
- `scratch_database` - a database of the test's own, cloned from the freshly migrated
  one (`database_template`) and dropped afterwards; its `engine` and `alembic_env`
  replace the shared ones

Rules specific to this suite:

- Every test module declares `pytestmark = pytest.mark.asyncio(loop_scope="session")`: the
  engine is session-scoped, and an asyncpg connection cannot cross event loops. The
  `integration` marker itself is applied by location, so it cannot be forgotten.
- Prefer `db_session` - its rollback is what keeps tests from seeing each other's rows. A
  test that has to commit deletes what it committed.
- A test that cannot run on the shared database - a migration run backwards over the
  tables other tests write, a data migration asserting what an untouched database ends up
  with - runs on `scratch_database`: it takes the fixture directly
  (`test_the_chain_reverses_and_reapplies` in
  `tests/integration/src/core/database/test_migrations.py`), or its module overrides
  `integration_engine` (and `alembic_env`, when it runs Alembic) with the fixture's
  fields, and every fixture built on the engine follows. It is not a way around cleaning
  up: a test that only commits cleans up.
- Scope queries with a per-test unique marker (`uuid4().hex[:8]`); the database is shared
  by the whole session, and `users` carries partial unique indexes on email and username.

### Redis contract suite

`tests/contract/redis/` runs every Lua script the template ships through the component
that owns it - refresh rotation, single-use challenges, the receiver's claims and the cache
version scripts against both `InMemoryRedis` and a real Redis, the rate limiter script
against a real Redis only.

- Take `redis_backend`: it is parametrized `fake` and `real`. The `real` param carries
  the `integration` marker, so `make test` runs the fake half without Docker and
  `make test-integration` runs the real half against the throwaway Redis in
  `infra/docker-compose.test.yml` (CI: a `redis` service in `integration-tests`).
- A scenario that only makes sense on Redis itself - a race over separate connections,
  the limiter (the fake answers `evalsha` from overrides) - takes `real_redis`, plus
  `redis_client_factory` for extra connections. Those fixtures mark the test
  `integration` by themselves.
- The real fixtures FLUSHALL the instance and refuse to run unless `REDIS_TEST_INSTANCE`
  names the `host:port` the settings reach (`REDIS_HOST:REDIS_PORT`); only
  `make test-integration` and CI set it, each to the Redis it started.
- When a `[real]` item fails and its `[fake]` twin passes, decide which behaviour is
  intended: real Redis shows what the script does, not what it should do. If the script
  is right, fix `tests/fakes/redis.py`; if it is not, fix the script. Never relax the
  expectation to make both agree.
- A new Lua script, or a change to how the fake answers one, comes with scenarios here.
- No scenario waits for a TTL: assert `ttl`/`pttl`, or delete the key.

## 7) Unit test example

```python
from src.event_log.actor import Actor
from src.user.schemas import UserProfileUpdateModel
from src.user.usecases.update_profile import UpdateUserProfileUseCase
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeUnitOfWork
from tests.fakes.users import FakeUsersRepository


async def test_update_profile_changes_only_the_caller(fake_session, cache):
    user = build_user(first_name="Ada")
    users = FakeUsersRepository(user)
    uow = FakeUnitOfWork(session=fake_session, repositories={"users": users})
    use_case = UpdateUserProfileUseCase(uow=uow, cache=cache)

    result = await use_case.execute(
        data=UserProfileUpdateModel(first_name="Grace"),
        user_id=user.id,
        actor=Actor.user(user.id),
    )

    assert result.first_name == "Grace"
    assert users.stranger.first_name == "Test"
    uow.commit.assert_awaited_once()
    assert uow.published_codes == ["user.profile_updated"]
```

`FakeUsersRepository` (`tests/fakes/users.py`) applies the filters it is given and holds
somebody else's row first, so a use case that lost its `id` filter would rename the
stranger and fail this test. Repositories are passed to `FakeUnitOfWork` by the name of
their property on `ApplicationUnitOfWork`.

## 8) API test example

```python
from src.user.auth.dependencies import get_authenticated_user
from tests.factories.user_factory import build_user
from tests.helpers.providers import ProvideValue


async def test_me_returns_the_signed_in_user(
    async_client_with_fakes, dependency_overrides
):
    user = build_user(email="ada@example.com")
    dependency_overrides.set(get_authenticated_user, ProvideValue(user))

    response = await async_client_with_fakes.get("/v1/users/me")

    assert response.status_code == 200
    assert response.json()["email"] == "ada@example.com"


async def test_me_without_a_token_answers_401(async_client_with_fakes):
    response = await async_client_with_fakes.get("/v1/users/me")

    assert response.status_code == 401
    assert response.json()["code"] == "unauthorized"
```

Most routes take the caller from `get_current_user`; `/me` is the one that takes
`get_authenticated_user`.

## 9) Quality checklist before finishing

- Happy path is covered.
- At least one error path is covered.
- Key side effects are verified.
- No unnecessary mocks or bloated setup.
- Tests are independent: both suites run in random order (`pytest-randomly`), so a test that relies on a neighbour's leftovers fails on some seed. Fix the leak in the test or fixture; never pin the order or turn randomization off for one test.
- No dependency on local machine state or secrets.
- Style and naming are consistent.
- Relevant test scope was executed locally.

## 10) Run commands

- Run all unit tests: `make test` (integration tests are deselected by default, so no Docker is needed)
- Run the integration suite: `make test-integration` (needs Docker; starts a throwaway PostgreSQL and Redis)
- Run both: `make test-all`
- Run in parallel: `n=auto` (or a number) on `make test`, `make test-cov` or `make test-integration`. Every xdist worker migrates its own database (`<POSTGRES_DB>_gw<N>`, `worker_database` in `tests/integration/conftest.py`), and `real_redis` holds a lock so one real-Redis test runs at a time. A new resource two workers could share (a database, a port, a file, a bucket) is keyed through `PYTEST_XDIST_WORKER` the same way, and test ids carry no `uuid4()` or clock value (`tests/unit/test_collection_determinism.py`).
- `-n auto` starts one worker per CPU, each with its own PostgreSQL connections, and the test server keeps `max_connections=100`: on a big host cap it with `PYTEST_XDIST_AUTO_NUM_WORKERS=8`.
- A killed parallel run leaves its databases behind on a server that outlives it (`<POSTGRES_DB>_gw<N>`, `template_gw<N>_*`, `scratch_gw<N>_*`); the throwaway server of `make test-integration` takes them with it, and on a long-lived one the next run drops the worker databases of the workers it starts. `template_gw*`, `scratch_gw*` and the databases of workers it did not start are dropped by hand.
- Run one file: `TESTING=true python -m pytest tests/unit/src/<module>/test_<name>.py -v`
- Run one test: `TESTING=true python -m pytest tests/unit/src/<module>/test_<name>.py::test_<scenario> -v`
- Stop on first failure: `TESTING=true python -m pytest tests/unit/src/<module> -x`
- Re-run only failed tests: `TESTING=true python -m pytest tests/unit/src/<module> --lf`
- Reproduce an order: the run header prints `Using --randomly-seed=<N>`; pass it back with `TESTING=true python -m pytest --randomly-seed=<N>` or `PYTEST_ADDOPTS="--randomly-seed=<N>" make test` (also `make test-integration`). `-p no:randomly` runs in file order while you bisect.
- Replay a failure of a parallel run serially, with its seed: `TESTING=true python -m pytest --randomly-seed=<N> <failing test>`, or `PYTEST_ADDOPTS="--randomly-seed=<N> -k <test name>" make test-integration` for an integration test. If it then passes, the failure line names its worker (`[gw3] FAILED`, in CI's log too), and the tests that worker ran before it are the suspects.

## 11) Anti-patterns (do not do this)

- Testing private internals instead of the public contract.
- Making network calls in unit tests.
- Using uncontrolled randomness (flake-prone tests).
- Mixing multiple business scenarios in one test.
