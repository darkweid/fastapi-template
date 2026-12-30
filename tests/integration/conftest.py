# ruff: noqa: E402 -- TESTING must be set before any src.* import triggers config load
import os

os.environ.setdefault("TESTING", "true")

from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import make_url, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from src.main.config import get_settings

INTEGRATION_ROOT = Path(__file__).resolve().parent
# tests/integration -> tests -> repo root, which is where alembic.ini lives and what
# `python -m alembic` must run from.
REPO_ROOT = INTEGRATION_ROOT.parents[1]


def pytest_itemcollected(item: pytest.Item) -> None:
    """Mark everything under tests/integration as `integration`: a forgotten
    `pytestmark` would leak a database test into `make test`. This hook fires as each
    item is created, before the `-m` deselection reads the marker."""
    if item.path is not None and INTEGRATION_ROOT in item.path.resolve().parents:
        item.add_marker(pytest.mark.integration)


def _alembic_environment(**overrides: str) -> dict[str, str]:
    """Environment for an Alembic subprocess.

    The caller's POSTGRES_HOST and POSTGRES_PORT win over `.env.test`: the
    container's port is known only at run time. So does a variable in `overrides`,
    which is how a scratch database is named.
    """
    return {**os.environ, "TESTING": "true", **overrides}


@pytest.fixture(scope="session")
def alembic_env() -> dict[str, str]:
    """Alembic against the session's test database. `migrated_database` does not take
    it: a module on a scratch database overrides this fixture at function scope, and
    that would be a ScopeMismatch."""
    return _alembic_environment()


@pytest.fixture(scope="session")
def migrated_database(worker_database: None) -> None:
    """Apply the whole Alembic chain to an empty database once per session, which also
    proves that it still applies from scratch."""
    get_settings.cache_clear()
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=True,
        cwd=REPO_ROOT,
        env=_alembic_environment(),
    )


async def _run_on_server(statement: str) -> None:
    """CREATE and DROP DATABASE run outside a transaction, with nobody connected to the
    database they copy or drop: hence a maintenance database, `template1` when
    `postgres` is itself the one copied."""
    source = get_settings().postgres.POSTGRES_DB
    maintenance = "template1" if source == "postgres" else "postgres"
    url = make_url(get_settings().postgres.dsn_async).set(database=maintenance)
    engine = create_async_engine(url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as connection:
            await connection.execute(text(statement))
    finally:
        await engine.dispose()


def _worker_tag() -> str:
    """`gw3_` on an xdist worker, empty on a serial run: a database left by a killed
    run then names the worker that made it."""
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    return f"{worker}_" if worker else ""


def _quoted(name: str) -> str:
    """A database name as a SQL identifier; `POSTGRES_DB` may carry a double quote."""
    return postgresql.dialect().identifier_preparer.quote_identifier(name)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def worker_database() -> AsyncGenerator[None]:
    """The database of this xdist worker, dropped after the session; a serial run uses
    the server's own. Dropped first as well: a killed run leaves it behind."""
    if not os.environ.get("PYTEST_XDIST_WORKER"):
        yield
        return
    database = get_settings().postgres.POSTGRES_DB
    # Only a database tests/conftest.py named for this worker may be dropped.
    if database != os.environ.get("TEST_WORKER_DATABASE"):
        raise RuntimeError(
            f"POSTGRES_DB {database!r} was not named by tests/conftest.py for xdist "
            "worker, refusing to drop it"
        )
    name = _quoted(database)
    await _run_on_server(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    await _run_on_server(f"CREATE DATABASE {name}")
    try:
        yield
    finally:
        await _run_on_server(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def database_template(migrated_database: None) -> AsyncGenerator[str]:
    """A copy of the test database before any test writes a row: what `scratch_database`
    clones.

    Taken ahead of `integration_engine`, because PostgreSQL refuses to copy a
    database anyone is connected to. The name is generated: a derived one past 63
    bytes is truncated and could be the source itself.
    """
    source = get_settings().postgres.POSTGRES_DB
    name = f"template_{_worker_tag()}{uuid4().hex}"
    await _run_on_server(f"CREATE DATABASE {_quoted(name)} TEMPLATE {_quoted(source)}")
    try:
        yield name
    finally:
        await _run_on_server(f"DROP DATABASE IF EXISTS {_quoted(name)} WITH (FORCE)")


@dataclass(frozen=True)
class ScratchDatabase:
    engine: AsyncEngine
    alembic_env: dict[str, str]


@pytest_asyncio.fixture(loop_scope="session")
async def scratch_database(
    database_template: str,
) -> AsyncGenerator[ScratchDatabase]:
    """A database of the test's own, freshly migrated and dropped afterwards.

    Only for a test that cannot share the session database: a migration run
    backwards, or a data migration asserting an untouched result. A module may
    override `integration_engine` (and `alembic_env`) with this fixture's fields,
    and `db_session` follows.
    """
    name = f"scratch_{_worker_tag()}{uuid4().hex}"
    await _run_on_server(
        f"CREATE DATABASE {_quoted(name)} TEMPLATE {_quoted(database_template)}"
    )
    engine = create_async_engine(
        make_url(get_settings().postgres.dsn_async).set(database=name),
        connect_args={"statement_cache_size": 0},
    )
    try:
        yield ScratchDatabase(
            engine=engine,
            alembic_env=_alembic_environment(POSTGRES_DB=name),
        )
    finally:
        await engine.dispose()
        await _run_on_server(f"DROP DATABASE IF EXISTS {_quoted(name)} WITH (FORCE)")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def integration_engine(
    database_template: str,
) -> AsyncGenerator[AsyncEngine]:
    """Real engine against the test database, shared by the whole session.

    An asyncpg connection cannot cross event loops, so every test drawing on it
    declares `pytestmark = pytest.mark.asyncio(loop_scope="session")` as well.
    Prepared-statement caching is off: a migration test recreates tables under
    pooled connections, and the InvalidCachedStatementError would surface in some
    later test.
    """
    engine = create_async_engine(
        get_settings().postgres.dsn_async,
        connect_args={"statement_cache_size": 0},
    )
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture(loop_scope="session")
async def db_session(integration_engine: AsyncEngine) -> AsyncGenerator[AsyncSession]:
    """Session whose work is rolled back afterwards, so tests do not see each other's rows."""
    async with AsyncSession(integration_engine, expire_on_commit=False) as session:
        yield session
        await session.rollback()
