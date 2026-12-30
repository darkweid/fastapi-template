# TEST GUIDE

This document is a single, universal testing standard for the template.
The goal is simple: write solid tests quickly and consistently, without tying the process to any specific domain.

## 1) Goal and boundaries

- Test behavior and contracts, not internal implementation details.
- One test - one scenario.
- Tests should be deterministic, isolated, and easy to read.
- Do not duplicate business logic inside tests.
- For unit and API integration tests in this template, avoid real external systems (network, Redis, S3, DB). The exceptions are `tests/integration/`, which reaches a real database, and the real half of `tests/contract/redis/`, which reaches a real Redis - see section 6.

## 2) Required workflow

1. Read the target component and its dependencies.
2. Decide what kind of test you need:
- Unit (use case/service/helper)
- API/integration at FastAPI level (via test client)
- Contract/infrastructure (if the task specifically requires it)
3. Build a minimal scenario matrix:
- Happy path
- Unhappy path (validation errors, not found, forbidden, etc.)
- Edge cases (empty values, boundaries, repeated calls)
4. Prepare fixtures and test data (reuse existing ones).
5. Decide whether a docstring is needed using the docstring decision rule.
6. Verify side effects:
- dependency calls
- commit/rollback
- state changes
7. Run the relevant tests.
8. Check that style and naming match project conventions.

## 3) Structure and naming

- Application code from `src/` should be tested under `tests/unit/src/` with a mirrored path.
- `tests/unit/src/note/` is the reference suite for a new domain module - the same
  role `src/note/` plays for the code: CRUD, ownership and list-query coverage
  with no auth-specific baggage.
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

- Follow Arrange/Act/Assert (or given/when/then).
- `Docstring rule (GWT)`:
- Default: no docstring.
- A GWT docstring is required only when the test describes a business rule, a non-obvious scenario, or a critical unhappy-path with meaningful side effects.
- A GWT docstring is not allowed for trivial, purely technical, or self-explanatory tests.
- If a docstring only repeats the test name or lists mocks/internal wiring, remove it.
- `Docstring decision rule`:
- If test is domain rule OR non-obvious OR critical unhappy-path -> docstring required.
- Else -> no docstring.
- If a docstring is required, use this format:
```text
"""
Given: <precondition>
When: <action>
Then: <expected result>
"""
```
- Typical places where docstrings are often required: auth/user domain flows, business use cases/services, policy-heavy unhappy paths.
- Typical places where docstrings are usually not allowed: low-level `tests/unit/src/core/*`, `tests/unit/src/main/*`, `tests/unit/src/system/*`, and trivial mapping/wiring tests.
- Quality bar for GWT docstrings:
- The docstring must add information that is not already obvious from the test name.
- `Given` describes domain context, not mocks/internal setup.
- `When` describes one action, not a multi-step chain.
- `Then` describes an observable outcome (output, state, event), not internal calls.
- One test should have one failure reason; avoid overloaded `Then` blocks.
- Counter-example (bad, remove):
```text
Given: domain preconditions are set.
When: the action is executed.
Then: expected business outcome is returned.
```
- Counter-example (good, keep):
```text
Given: the session has rotated on to another refresh token.
When: refresh token rotation is executed with the rotated-out jti.
Then: the token's session is invalidated and UnauthorizedException is raised.
```
- Assert only observable behavior:
- return value
- raised exception
- dependency calls
- storage/state changes
- In unit tests, mock external dependencies and I/O.
- In API tests, use the application test client and dependency overrides.
- Avoid brittle assertions (exact log text, incidental implementation details).
- It is fine to have multiple assertions in one assert block if they belong to the same scenario.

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
- `tests/fakes/` - in-memory/fake implementations. A test that needs users takes
  `FakeUsersRepository` (`users.py`): it applies the filters it is given and holds
  somebody else's row first, so a query that lost its filter fails the test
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

## 7) Minimal unit test template

```python
async def test_execute_with_valid_input_returns_expected_result(fake_uow):
    # Given
    usecase = ...
    fake_uow.some_repo.get_single.return_value = ...

    # When
    result = await usecase.execute(...)

    # Then
    assert result == ...
    fake_uow.commit.assert_awaited_once()
```

## 8) Minimal API test template

```python
async def test_get_resource_returns_200(async_client_with_fakes):
    # When
    response = await async_client_with_fakes.get("/v1/resource")

    # Then
    assert response.status_code == 200
    payload = response.json()
    assert "data" in payload
```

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
- Run in parallel: `n=auto` (or a number) on `make test`, `make test-cov` or `make test-integration`. Every xdist worker migrates its own database (`<POSTGRES_DB>_gw<N>`, `worker_database` in `tests/integration/conftest.py`), and `real_redis` holds a lock so one real-Redis test runs at a time; a new shared resource is keyed per worker through `PYTEST_XDIST_WORKER` the same way.
- A killed parallel run leaves its databases behind on a server that outlives it (`<POSTGRES_DB>_gw<N>`, `template_gw<N>_*`, `scratch_gw<N>_*`); the throwaway server of `make test-integration` takes them with it, and on a long-lived one the next run drops the worker databases of the workers it starts. `template_gw*`, `scratch_gw*` and the databases of workers it did not start are dropped by hand.
- Run one file: `TESTING=true python -m pytest tests/unit/src/<module>/test_<name>.py -v`
- Run one test: `TESTING=true python -m pytest tests/unit/src/<module>/test_<name>.py::test_<scenario> -v`
- Stop on first failure: `TESTING=true python -m pytest tests/unit/src/<module> -x`
- Re-run only failed tests: `TESTING=true python -m pytest tests/unit/src/<module> --lf`
- Reproduce an order: the run header prints `Using --randomly-seed=<N>`; pass it back with `TESTING=true python -m pytest --randomly-seed=<N>` or `PYTEST_ADDOPTS="--randomly-seed=<N>" make test` (also `make test-integration`). `-p no:randomly` runs in file order. A failure from a `-n` run is replayed serially with the same seed; if it then passes, the failure line names its worker (`[gw3] FAILED`), and the tests that worker ran before it are the suspects.

## 11) Anti-patterns (do not do this)

- Testing private internals instead of the public contract.
- Making network calls in unit tests.
- Using uncontrolled randomness (flake-prone tests).
- Mixing multiple business scenarios in one test.

## 12) Expected output format for test work

When adding tests, always include:

1. A short list of scenarios you added.
2. A list of changed files.
3. Which test commands you ran and the result.
4. What is intentionally not covered yet (if anything).
