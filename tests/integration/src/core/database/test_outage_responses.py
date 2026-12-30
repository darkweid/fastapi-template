"""What a request answers when PostgreSQL goes away, and when it merely refuses.

Which exception a lost or refused connection surfaces as is decided by asyncpg and
SQLAlchemy together, so only the real pair shows it: none of these is an
OperationalError until the engine's `do_connect` listener makes one.
"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
import contextlib
import logging
import socket
import sys
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
import httpx2
import pytest
import pytest_asyncio
from sqlalchemy import event, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from src.core.auth.dependencies import load_principal
import src.core.database.bounded_connection as bounded_connection
from src.core.database.engine import (
    connect_or_operational_error,
    engine as api_engine,
    session_timeouts,
    tasks_engine,
)
from src.core.database.transactions import set_local_statement_timeout
from src.core.database.uow import ApplicationUnitOfWork
import src.core.middleware as middleware
from src.event_log.actor import Actor
from src.main.config import config, get_settings
from src.user.events import UserSignedIn
from src.user.repositories import UserRepository
from tests.helpers.silent_proxy import SilentProxy

pytestmark = pytest.mark.asyncio(loop_scope="session")

WAIT_SECONDS = 10
Handler = Callable[[], Awaitable[Any]]


def build_engine(url: Any = None, **options: Any) -> AsyncEngine:
    connect_args = {"statement_cache_size": 0, **options.pop("connect_args", {})}
    engine = create_async_engine(
        url or get_settings().postgres.dsn_async,
        hide_parameters=True,
        pool_pre_ping=True,
        connect_args=connect_args,
        **options,
    )
    event.listen(engine.sync_engine, "do_connect", connect_or_operational_error)
    return engine


@pytest_asyncio.fixture(loop_scope="session")
async def engine(database_template: str) -> AsyncGenerator[AsyncEngine]:
    engine = build_engine()
    yield engine
    await engine.dispose()


@pytest.fixture
def reported(monkeypatch: pytest.MonkeyPatch) -> list[BaseException]:
    captured: list[BaseException] = []
    monkeypatch.setattr(middleware.sentry_sdk, "capture_exception", captured.append)
    return captured


async def answer(handler: Handler) -> httpx2.Response:
    app = FastAPI()
    middleware.register_middlewares(app)

    @app.get("/")
    async def endpoint() -> None:
        await handler()

    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as http:
        return await asyncio.wait_for(http.get("/"), WAIT_SECONDS)


def select_one(engine: AsyncEngine) -> Handler:
    async def handler() -> None:
        async with AsyncSession(engine) as session:
            await session.execute(text("SELECT 1"))

    return handler


async def backend_pid(session: AsyncSession) -> int:
    return int((await session.execute(text("SELECT pg_backend_pid()"))).scalar_one())


async def terminate(pid: int) -> None:
    """Kill the backend and wait until the server has let go of it."""
    killer = create_async_engine(get_settings().postgres.dsn_async)
    try:
        async with killer.connect() as connection:
            await connection.execute(
                text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid}
            )
    finally:
        await killer.dispose()


def assert_outage(response: httpx2.Response, reported: list[BaseException]) -> None:
    assert (response.status_code, response.json()["code"]) == (
        503,
        "service_unavailable",
    )
    assert len(reported) == 1


async def test_a_refused_connection_is_an_outage(
    reported: list[BaseException],
) -> None:
    # The local port of an open connection: taken, so nothing else listens on it,
    # and refused at once, where macOS lets a merely bound one time out.
    with (
        socket.create_server(("127.0.0.1", 0)) as server,
        socket.create_connection(server.getsockname()) as held,
    ):
        engine = build_engine(
            make_url(get_settings().postgres.dsn_async).set(
                host="127.0.0.1", port=held.getsockname()[1]
            )
        )
        response = await answer(select_one(engine))

    assert_outage(response, reported)
    assert str(reported[0]) == "OperationalError driver=ConnectionRefusedError"


@pytest.fixture
def no_name_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: Any, **__: Any) -> None:
        raise socket.gaierror(socket.EAI_NONAME, "unknown host")

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", fail)


async def test_an_unresolved_host_is_an_outage(
    no_name_resolves: None, reported: list[BaseException]
) -> None:
    engine = build_engine(
        make_url(get_settings().postgres.dsn_async).set(host="database.invalid")
    )

    assert_outage(await answer(select_one(engine)), reported)
    assert "driver=gaierror" in str(reported[0])


async def test_a_server_that_never_answers_the_handshake_is_an_outage(
    reported: list[BaseException],
) -> None:
    async def hold(_: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await asyncio.sleep(WAIT_SECONDS)
        writer.close()

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    engine = build_engine(
        make_url(get_settings().postgres.dsn_async).set(
            host="127.0.0.1", port=server.sockets[0].getsockname()[1]
        ),
        connect_args={"timeout": 0.2},
    )
    try:
        assert_outage(await answer(select_one(engine)), reported)
    finally:
        server.close()
    assert "driver=TimeoutError" in str(reported[0])


async def test_an_exhausted_pool_is_an_outage(
    database_template: str, reported: list[BaseException]
) -> None:
    engine = build_engine(pool_size=1, max_overflow=0, pool_timeout=0.1)
    try:
        async with engine.connect():
            response = await answer(select_one(engine))
    finally:
        await engine.dispose()

    assert_outage(response, reported)


async def test_a_connection_killed_mid_query_is_an_outage(
    engine: AsyncEngine, reported: list[BaseException]
) -> None:
    async def handler() -> None:
        async with AsyncSession(engine) as session:
            pid = await backend_pid(session)
            sleeping = asyncio.create_task(session.execute(text("SELECT pg_sleep(30)")))
            await asyncio.sleep(0)
            await terminate(pid)
            await sleeping

    assert_outage(await answer(handler), reported)


async def test_a_connection_reset_mid_query_is_an_outage(
    engine: AsyncEngine, reported: list[BaseException]
) -> None:
    async def handler() -> None:
        async with AsyncSession(engine) as session:
            pid = await backend_pid(session)
            connection = await session.connection()
            raw = (await connection.get_raw_connection()).driver_connection
            sleeping = asyncio.create_task(session.execute(text("SELECT pg_sleep(30)")))
            await asyncio.sleep(0.05)
            # What a TCP reset looks like to the protocol, without a proxy.
            raw._protocol.connection_lost(ConnectionResetError())
            # The server sleeps on, and nobody may copy a database in use.
            await terminate(pid)
            await sleeping

    assert_outage(await answer(handler), reported)


async def test_a_connection_killed_before_the_commit_is_an_outage(
    engine: AsyncEngine, reported: list[BaseException]
) -> None:
    async def handler() -> None:
        async with AsyncSession(engine) as session:
            async with ApplicationUnitOfWork(session) as uow:
                await terminate(await backend_pid(uow.session))
                await uow.commit()

    assert_outage(await answer(handler), reported)


async def test_a_rollback_on_a_killed_connection_does_not_hide_the_outage(
    engine: AsyncEngine, reported: list[BaseException]
) -> None:
    """The unit of work rolls back on the way out of the failure."""

    async def handler() -> None:
        async with AsyncSession(engine) as session:
            async with ApplicationUnitOfWork(session) as uow:
                await terminate(await backend_pid(uow.session))
                await uow.session.execute(text("SELECT 1"))

    assert_outage(await answer(handler), reported)


async def test_a_bare_rollback_on_a_killed_connection_is_an_outage(
    engine: AsyncEngine, reported: list[BaseException]
) -> None:
    async def handler() -> None:
        async with AsyncSession(engine) as session:
            await terminate(await backend_pid(session))
            await session.rollback()

    assert_outage(await answer(handler), reported)


async def test_a_journal_write_on_a_killed_connection_is_an_outage(
    engine: AsyncEngine, reported: list[BaseException]
) -> None:
    async def handler() -> None:
        async with AsyncSession(engine) as session:
            async with ApplicationUnitOfWork(session) as uow:
                await terminate(await backend_pid(uow.session))
                await uow.publish(Actor.system(), UserSignedIn(object_id=uuid4()))
                await uow.commit()

    assert_outage(await answer(handler), reported)


async def test_an_unreachable_database_in_the_auth_dependency_is_an_outage(
    no_name_resolves: None,
    reported: list[BaseException],
) -> None:
    engine = build_engine(
        make_url(get_settings().postgres.dsn_async).set(host="database.invalid")
    )

    async def handler() -> None:
        async with AsyncSession(engine) as session:
            await load_principal(session, UserRepository(), str(uuid4()))

    assert_outage(await answer(handler), reported)


async def test_a_connection_killed_in_the_auth_dependency_is_an_outage(
    engine: AsyncEngine,
    reported: list[BaseException],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def handler() -> None:
        async with AsyncSession(engine) as session:
            repository = UserRepository()
            read = repository.get_single

            async def read_after_kill(*args: Any, **filters: Any) -> Any:
                await terminate(await backend_pid(session))
                return await read(*args, **filters)

            monkeypatch.setattr(repository, "get_single", read_after_kill)
            await load_principal(session, repository, str(uuid4()))

    assert_outage(await answer(handler), reported)


@contextlib.asynccontextmanager
async def login_role(options: str) -> AsyncGenerator[str]:
    name = f"outage_{uuid4().hex[:12]}"
    admin = create_async_engine(
        get_settings().postgres.dsn_async, isolation_level="AUTOCOMMIT"
    )
    try:
        async with admin.connect() as connection:
            await connection.execute(
                text(f"CREATE ROLE {name} LOGIN PASSWORD 'role-pw' {options}")
            )
            try:
                yield name
            finally:
                await connection.execute(text(f"DROP ROLE {name}"))
    finally:
        await admin.dispose()


async def test_no_connection_slot_is_an_outage(
    database_template: str, reported: list[BaseException]
) -> None:
    async with login_role("CONNECTION LIMIT 0") as role:
        engine = build_engine(
            make_url(get_settings().postgres.dsn_async).set(
                username=role, password="role-pw"
            )
        )
        response = await answer(select_one(engine))

    assert_outage(response, reported)
    assert "sqlstate=53300" in str(reported[0])


@pytest.mark.parametrize(
    ("url", "sqlstate"),
    [({"password": "wrong"}, "28P01"), ({"database": "missing"}, "3D000")],
    ids=["password", "database"],
)
async def test_a_misconfigured_connection_is_not_an_outage(
    database_template: str,
    reported: list[BaseException],
    url: dict[str, str],
    sqlstate: str,
) -> None:
    """A 503 says "try later", and no later try succeeds."""
    engine = build_engine(make_url(get_settings().postgres.dsn_async).set(**url))

    response = await answer(select_one(engine))

    assert response.status_code == 500
    assert f"sqlstate={sqlstate}" in str(reported[0])


async def test_a_statement_timeout_is_not_an_outage(
    engine: AsyncEngine, reported: list[BaseException]
) -> None:
    async def handler() -> None:
        async with AsyncSession(engine) as session:
            await session.execute(text("SET LOCAL statement_timeout = 10"))
            await session.execute(text("SELECT pg_sleep(5)"))

    response = await answer(handler)

    assert response.status_code == 500
    assert "sqlstate=57014" in str(reported[0])


async def test_a_bound_value_the_driver_refuses_stays_out_of_the_report(
    engine: AsyncEngine,
    reported: list[BaseException],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """asyncpg quotes the value in its own text, which hide_parameters does not
    touch, and the class it raises derives from its InterfaceError."""
    value = "secret@example.com"

    async def handler() -> None:
        async with AsyncSession(engine) as session:
            await session.execute(text("SELECT CAST(:n AS integer)"), {"n": value})

    middleware.logger.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG)
    try:
        response = await answer(handler)
    finally:
        middleware.logger.removeHandler(caplog.handler)

    assert response.status_code == 500
    assert value not in caplog.text
    assert "driver=DataError" in caplog.text
    assert value not in str(reported[0])
    assert reported[0].__cause__ is None


@pytest_asyncio.fixture(loop_scope="session")
async def proxy(database_template: str) -> AsyncGenerator[SilentProxy]:
    settings = get_settings().postgres
    async with SilentProxy(
        settings.POSTGRES_HOST, settings.POSTGRES_PORT
    ).running() as proxy:
        yield proxy


@contextlib.asynccontextmanager
async def through(proxy: SilentProxy, engine: AsyncEngine) -> AsyncGenerator[None]:
    """The application's own engine, its next connections led through the proxy."""

    def redirect(_dialect: Any, _record: Any, _cargs: Any, cparams: Any) -> None:
        cparams.update(host="127.0.0.1", port=proxy.port)

    await engine.dispose()
    # The engine's listener opens the connection, so the redirect goes first.
    connect = (engine.sync_engine, "do_connect", connect_or_operational_error)
    event.remove(*connect)
    event.listen(engine.sync_engine, "do_connect", redirect)
    event.listen(*connect)
    try:
        yield
    finally:
        event.remove(engine.sync_engine, "do_connect", redirect)
        await engine.dispose()


@pytest.fixture
def short_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The API engine gives up half a second into a statement, a check sooner."""
    monkeypatch.setattr(
        bounded_connection,
        "STATEMENT_GRACE_SECONDS",
        0.5 - config.postgres.DB_STATEMENT_TIMEOUT_SECONDS,
    )
    monkeypatch.setattr(bounded_connection, "CONNECTION_CHECK_SECONDS", 0.3)


@pytest.mark.parametrize("failing", ["statement", "batch", "commit", "rollback"])
async def test_a_server_that_falls_silent_is_an_outage(
    proxy: SilentProxy,
    short_bounds: None,
    reported: list[BaseException],
    failing: str,
) -> None:
    """The server's own statement_timeout cannot end a wait for a lost answer."""

    async def handler() -> None:
        async with AsyncSession(api_engine) as session:
            await session.execute(text("SELECT 1"))
            proxy.silence()
            if failing == "statement":
                await session.execute(text("SELECT 2"))
            if failing == "batch":
                await session.execute(text("SELECT :n"), [{"n": "2"}, {"n": "3"}])
            if failing == "rollback":
                await session.rollback()
            await session.commit()

    async with through(proxy, api_engine):
        assert_outage(await answer(handler), reported)
        assert (await answer(select_one(api_engine))).status_code == 200


@pytest.mark.parametrize("pooled", [api_engine, tasks_engine], ids=["api", "tasks"])
async def test_a_pooled_connection_that_went_silent_is_replaced(
    proxy: SilentProxy,
    short_bounds: None,
    reported: list[BaseException],
    pooled: AsyncEngine,
) -> None:
    async with through(proxy, pooled):
        assert (await answer(select_one(pooled))).status_code == 200
        proxy.silence()
        assert (await answer(select_one(pooled))).status_code == 200

    assert reported == []


async def test_a_statement_cancelled_during_silence_leaves_no_dirty_connection(
    proxy: SilentProxy, reported: list[BaseException]
) -> None:
    async with through(proxy, api_engine):
        async with AsyncSession(api_engine) as session:
            await session.execute(text("SELECT 1"))
            proxy.silence()
            waiting = asyncio.create_task(session.execute(text("SELECT 2")))
            await asyncio.sleep(0.05)
            waiting.cancel()
            with pytest.raises(asyncio.CancelledError):
                await waiting
        assert (await answer(select_one(api_engine))).status_code == 200


@pytest_asyncio.fixture(loop_scope="session")
async def limited_engine(
    database_template: str, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[AsyncEngine]:
    """The server cuts a statement at 0.6 s, the client gives up at 0.8 s."""
    monkeypatch.setattr(bounded_connection, "STATEMENT_GRACE_SECONDS", 0.2)
    engine = build_engine(
        pool_size=1,
        max_overflow=0,
        connect_args=session_timeouts(statement_timeout_seconds=0.6),
    )
    yield engine
    await engine.dispose()


async def test_a_statement_the_server_cuts_keeps_the_connection(
    limited_engine: AsyncEngine,
) -> None:
    async with AsyncSession(limited_engine) as session:
        before = await backend_pid(session)
        with pytest.raises(DBAPIError) as caught:
            await session.execute(text("SELECT pg_sleep(5)"))
        await session.rollback()
        after = await backend_pid(session)

    assert getattr(caught.value.orig, "sqlstate", None) == "57014"
    assert after == before


@pytest.mark.parametrize("end", ["commit", "rollback"])
async def test_a_raised_statement_timeout_raises_the_client_bound_until_the_end(
    limited_engine: AsyncEngine, end: str
) -> None:
    # Held across the transaction: a return to the pool rolls back as well.
    async with (
        limited_engine.connect() as held,
        AsyncSession(bind=held) as session,
    ):
        await session.begin()
        await set_local_statement_timeout(session, 5)
        await session.execute(text("SELECT pg_sleep(1.2)"))
        connection = await session.connection()
        raw: Any = (await connection.get_raw_connection()).dbapi_connection
        raised = raw.statement_bound
        await getattr(session, end)()
        ended = raw.statement_bound

    assert raised == pytest.approx(5.2)
    assert ended == pytest.approx(0.8)


async def test_a_failed_commit_returns_the_client_bound_to_its_default(
    limited_engine: AsyncEngine, reported: list[BaseException]
) -> None:
    """The next borrower of the connection would wait as long as this one asked."""
    bounds = []

    async def handler() -> None:
        async with limited_engine.connect() as held, AsyncSession(bind=held) as session:
            await session.execute(
                text("CREATE TEMP TABLE parents (id int PRIMARY KEY)")
            )
            await session.execute(
                text(
                    "CREATE TEMP TABLE children (parent_id int "
                    "REFERENCES parents DEFERRABLE INITIALLY DEFERRED)"
                )
            )
            await session.commit()
            await session.execute(text("INSERT INTO children VALUES (1)"))
            await set_local_statement_timeout(session, 5)
            raw: Any = (await held.get_raw_connection()).dbapi_connection
            bounds.append(raw.statement_bound)
            try:
                await session.commit()
            finally:
                bounds.append(raw.statement_bound)

    response = await answer(handler)

    assert bounds == [pytest.approx(5.2), pytest.approx(0.8)]
    # COMMIT does not say which end of the key failed, so the text names both.
    assert (response.status_code, response.json()) == (
        400,
        {
            "code": "invalid_reference",
            "message": "Referenced resource does not exist or is still in use.",
        },
    )


async def test_a_limit_lowered_in_a_savepoint_does_not_outlive_its_rollback(
    limited_engine: AsyncEngine,
) -> None:
    """The server goes back to the higher limit; a client that did not would
    close a healthy connection."""
    async with AsyncSession(limited_engine) as session, session.begin():
        await set_local_statement_timeout(session, 5)
        savepoint = await session.begin_nested()
        await set_local_statement_timeout(session, 0.7)
        await savepoint.rollback()
        await session.execute(text("SELECT pg_sleep(1.2)"))


@pytest.mark.parametrize("pooled", [api_engine, tasks_engine], ids=["api", "tasks"])
async def test_the_kernel_probes_a_connection_that_went_silent(
    database_template: str, pooled: AsyncEngine
) -> None:
    """A statement of the tasks pool has no other limit. The options are set
    through a private attribute of asyncpg, so only a real connection shows it."""
    await pooled.dispose()
    try:
        async with pooled.connect() as connection:
            raw: Any = (await connection.get_raw_connection()).driver_connection
            connected = raw._transport.get_extra_info("socket")
            if sys.platform == "darwin":
                idle = socket.TCP_KEEPALIVE
            else:
                idle = socket.TCP_KEEPIDLE
            options = [
                connected.getsockopt(socket.IPPROTO_TCP, option)
                for option in (idle, socket.TCP_KEEPINTVL, socket.TCP_KEEPCNT)
            ]
            enabled = connected.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE)
    finally:
        await pooled.dispose()

    assert enabled
    assert options == [60, 10, 3]


async def test_a_batch_the_server_is_slow_to_read_ends_at_the_client_bound(
    limited_engine: AsyncEngine,
) -> None:
    """The rows fill both socket buffers, so asyncpg waits to write rather than
    for an answer, and closing the connection does not end that wait by itself."""
    rows = [{"seconds": 0.2, "body": "x" * 1_000_000} for _ in range(40)]

    statement = text(
        "INSERT INTO batch SELECT CAST(:body AS text) "
        "FROM (SELECT pg_sleep(:seconds)) AS slow"
    )

    async with AsyncSession(limited_engine) as session:
        await session.execute(text("CREATE TEMP TABLE batch (body text)"))
        # Not wait_for: its cancellation would end the wait this looks for.
        batch = asyncio.create_task(session.execute(statement, rows))
        ended, _ = await asyncio.wait([batch], timeout=WAIT_SECONDS)
        batch.cancel()
        with pytest.raises(DBAPIError) as caught:
            await batch

    assert ended
    assert caught.value.connection_invalidated
