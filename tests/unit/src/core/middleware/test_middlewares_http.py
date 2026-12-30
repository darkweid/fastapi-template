import asyncio
import logging
import re
from typing import Any

from aiosmtplib import SMTPTimeoutError
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    InterfaceError,
    NotSupportedError,
    OperationalError,
    ProgrammingError,
    TimeoutError as PoolTimeoutError,
)
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from src.core.database.engine import connect_or_operational_error
import src.core.middleware as middleware
from src.core.request_context import _REQUEST_ID_PATTERN
from src.system.repositories import SystemRepository
from tests.helpers.logs import capture_logger


class DummyUnique:
    sqlstate = "23505"
    detail = "Key (email)=(test@example.com) already exists."

    def __str__(self) -> str:
        return self.detail


class DummyNotNull:
    sqlstate = "23502"
    detail = 'null value in column "username" of relation "users" violates not-null constraint'
    column_name = "username"

    def __str__(self) -> str:
        return self.detail


class DummyForeignKey:
    sqlstate = "23503"
    detail = 'insert or update on table "foo" violates foreign key constraint'

    def __str__(self) -> str:
        return self.detail


class DummyCheck:
    sqlstate = "23514"
    detail = "check constraint violated"

    def __str__(self) -> str:
        return self.detail


class DummyUnknown:
    sqlstate = "99999"
    detail = "some integrity issue"

    def __str__(self) -> str:
        return self.detail


class DummyOperational:
    orig = "connection refused"

    def __str__(self) -> str:
        return str(self.orig)


class DummyProgramming:
    orig = "syntax error"

    def __str__(self) -> str:
        return str(self.orig)


class DummyTransientDatabaseError(RuntimeError):
    pass


def make_cached_statement_error() -> NotSupportedError:
    return NotSupportedError(
        "SELECT 1",
        {},
        DummyTransientDatabaseError(
            "cached statement plan is invalid due to a database schema or "
            "configuration change"
        ),
    )


def make_invalidated_connection_error() -> OperationalError:
    return OperationalError(
        "SELECT 1",
        {},
        DummyTransientDatabaseError("server closed the connection unexpectedly"),
        connection_invalidated=True,
    )


def _make_app(exception_factory) -> FastAPI:
    app = FastAPI()
    middleware.register_middlewares(app)

    @app.get("/boom")
    async def boom() -> PlainTextResponse:  # type: ignore[return-type]
        raise exception_factory()

    @app.get("/ok")
    async def ok() -> PlainTextResponse:
        return PlainTextResponse("ok")

    @app.get("/docs")
    async def docs() -> PlainTextResponse:
        return PlainTextResponse("docs")

    return app


def _make_database_error_app() -> FastAPI:
    app = FastAPI()
    app.state.cached_statement_attempts = 0
    app.state.invalidated_connection_attempts = 0
    app.state.integrity_attempts = 0
    middleware.register_middlewares(app)

    @app.get("/cached-statement-plan")
    async def cached_statement_plan() -> dict[str, int]:
        app.state.cached_statement_attempts += 1
        raise make_cached_statement_error()

    @app.get("/invalidated-connection")
    async def invalidated_connection() -> dict[str, int]:
        app.state.invalidated_connection_attempts += 1
        raise make_invalidated_connection_error()

    @app.get("/integrity-error")
    async def integrity_error() -> dict[str, int]:
        app.state.integrity_attempts += 1
        raise IntegrityError(
            "INSERT INTO test",
            {},
            DummyTransientDatabaseError("integrity failed"),
        )

    return app


@pytest.fixture(autouse=True)
def _mute_sentry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        middleware.sentry_sdk, "capture_exception", lambda *_, **__: None
    )


def test_security_headers_added() -> None:
    app = _make_app(lambda: None)
    client = TestClient(app)

    resp = client.get("/ok")

    assert resp.status_code == 200
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.headers["X-Frame-Options"] == "DENY"
    assert (
        resp.headers["Strict-Transport-Security"]
        == "max-age=31536000; includeSubDomains; preload"
    )
    assert (
        resp.headers["Content-Security-Policy"]
        == middleware.STRICT_CONTENT_SECURITY_POLICY
    )
    assert resp.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert (
        resp.headers["Permissions-Policy"] == "camera=(), microphone=(), geolocation=()"
    )


def test_docs_route_uses_docs_content_security_policy() -> None:
    app = _make_app(lambda: None)
    client = TestClient(app)

    resp = client.get("/docs")

    assert resp.status_code == 200
    assert (
        resp.headers["Content-Security-Policy"]
        == middleware.DOCS_CONTENT_SECURITY_POLICY
    )


def test_integrity_unique_violation() -> None:
    app = _make_app(lambda: IntegrityError("msg", None, DummyUnique()))  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.get("/boom")

    assert resp.status_code == 409
    assert resp.json() == {
        "code": "already_exists",
        "message": "Resource already exists.",
    }
    assert "test@example.com" not in resp.text


def test_integrity_not_null_violation() -> None:
    app = _make_app(lambda: IntegrityError("msg", None, DummyNotNull()))  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.get("/boom")

    assert resp.status_code == 500
    assert resp.json() == {
        "code": "internal_error",
        "message": middleware.UNEXPECTED_ERROR_DETAIL,
    }


def test_integrity_foreign_key_violation() -> None:
    app = _make_app(lambda: IntegrityError("msg", None, DummyForeignKey()))  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.get("/boom")

    assert resp.status_code == 400
    assert resp.json() == {
        "code": "invalid_reference",
        "message": "Referenced resource does not exist.",
    }


def test_integrity_check_violation() -> None:
    app = _make_app(lambda: IntegrityError("msg", None, DummyCheck()))  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.get("/boom")

    assert resp.status_code == 500
    assert resp.json() == {
        "code": "internal_error",
        "message": middleware.UNEXPECTED_ERROR_DETAIL,
    }


def test_integrity_unknown_violation_defaults_to_500() -> None:
    app = _make_app(lambda: IntegrityError("msg", None, DummyUnknown()))  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.get("/boom")

    assert resp.status_code == 500
    assert resp.json() == {
        "code": "internal_error",
        "message": middleware.UNEXPECTED_ERROR_DETAIL,
    }


def test_operational_error() -> None:
    app = _make_app(lambda: OperationalError("msg", None, DummyOperational()))  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.get("/boom")

    assert resp.status_code == 503
    assert resp.json() == {
        "code": "service_unavailable",
        "message": "Database is temporarily unavailable. Please try again later.",
    }


def test_programming_error() -> None:
    app = _make_app(lambda: ProgrammingError("msg", None, DummyProgramming()))  # type: ignore[arg-type]
    client = TestClient(app)

    resp = client.get("/boom")

    assert resp.status_code == 500
    assert resp.json() == {
        "code": "internal_error",
        "message": middleware.UNEXPECTED_ERROR_DETAIL,
    }


def test_unexpected_error_middleware() -> None:
    class Unexpected(Exception):
        pass

    def factory() -> Exception:
        return Unexpected("boom")

    app = _make_app(factory)
    client = TestClient(app)

    resp = client.get("/boom")

    assert resp.status_code == 500
    assert resp.json() == {
        "code": "internal_error",
        "message": middleware.UNEXPECTED_ERROR_DETAIL,
    }


def test_cached_statement_plan_error_is_not_retried() -> None:
    app = _make_database_error_app()
    client = TestClient(app, raise_server_exceptions=False)

    resp = client.get("/cached-statement-plan")

    assert resp.status_code == 500
    assert resp.json() == {
        "code": "internal_error",
        "message": middleware.UNEXPECTED_ERROR_DETAIL,
    }
    assert app.state.cached_statement_attempts == 1


def test_invalidated_connection_error_is_not_retried() -> None:
    app = _make_database_error_app()
    client = TestClient(app, raise_server_exceptions=False)

    resp = client.get("/invalidated-connection")

    assert resp.status_code == 503
    assert resp.json() == {
        "code": "service_unavailable",
        "message": "Database is temporarily unavailable. Please try again later.",
    }
    assert app.state.invalidated_connection_attempts == 1


def test_database_error_middleware_does_not_retry_integrity_error() -> None:
    app = _make_database_error_app()
    client = TestClient(app, raise_server_exceptions=False)

    resp = client.get("/integrity-error")

    assert resp.status_code == 500
    assert resp.json() == {
        "code": "internal_error",
        "message": middleware.UNEXPECTED_ERROR_DETAIL,
    }
    assert app.state.integrity_attempts == 1


def test_response_carries_generated_request_id_when_none_supplied() -> None:
    app = _make_app(lambda: None)
    client = TestClient(app)

    resp = client.get("/ok")

    assert _REQUEST_ID_PATTERN.match(resp.headers["X-Request-ID"])


def test_response_echoes_valid_inbound_request_id() -> None:
    app = _make_app(lambda: None)
    client = TestClient(app)

    resp = client.get("/ok", headers={"X-Request-ID": "caller-supplied-id-123"})

    assert resp.headers["X-Request-ID"] == "caller-supplied-id-123"


def test_response_replaces_invalid_inbound_request_id() -> None:
    app = _make_app(lambda: None)
    client = TestClient(app)

    resp = client.get("/ok", headers={"X-Request-ID": "not valid\r\nheader value"})

    returned_id = resp.headers["X-Request-ID"]
    assert returned_id != "not valid\r\nheader value"
    assert _REQUEST_ID_PATTERN.match(returned_id)


def test_error_response_still_carries_request_id() -> None:
    # UnexpectedErrorMiddleware answers inside RequestIdMiddleware, so the
    # header must be on its response too.
    app = _make_app(lambda: RuntimeError("boom"))
    client = TestClient(app)

    resp = client.get("/boom")

    assert resp.status_code == 500
    assert _REQUEST_ID_PATTERN.match(resp.headers["X-Request-ID"])


def test_timing_log_record_carries_the_response_request_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Pins middleware registration order: RequestIdMiddleware must wrap
    # RequestTimingMiddleware so the id is still set in the contextvar
    # when the timing log line is emitted.
    app = _make_app(lambda: None)
    client = TestClient(app)

    middleware.timing_logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO, logger="src.request.timing")
    try:
        resp = client.get("/ok")
    finally:
        middleware.timing_logger.removeHandler(caplog.handler)

    timing_records = [r for r in caplog.records if r.name == "src.request.timing"]
    assert timing_records
    assert timing_records[0].request_id != "-"
    assert timing_records[0].request_id == resp.headers["X-Request-ID"]


class AsyncpgCheckViolationCause(Exception):
    sqlstate = "23514"
    constraint_name = "ck_users_age"
    table_name = "users"
    column_name = None


class AsyncpgAdaptedCheckViolation(Exception):
    """SQLAlchemy's asyncpg adapter: sqlstate copied, the rest on __cause__."""

    sqlstate = "23514"


def _asyncpg_check_violation() -> IntegrityError:
    driver_error = AsyncpgAdaptedCheckViolation(
        'new row violates check constraint "ck_users_age"\n'
        "DETAIL:  Failing row contains (secret@example.com, +998901234567)."
    )
    driver_error.__cause__ = AsyncpgCheckViolationCause()
    return IntegrityError(
        "INSERT INTO users", {"email": "secret@example.com"}, driver_error
    )


def test_integrity_error_reaches_logs_and_sentry_without_row_values(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The DETAIL line echoes the row, so a check violation once shipped a
    user's email and phone to the log and to Sentry."""
    captured: list[BaseException] = []
    monkeypatch.setattr(middleware.sentry_sdk, "capture_exception", captured.append)
    app = _make_app(_asyncpg_check_violation)
    middleware.logger.addHandler(caplog.handler)
    try:
        resp = TestClient(app).get("/boom")
    finally:
        middleware.logger.removeHandler(caplog.handler)

    assert resp.status_code == 500
    assert "secret@example.com" not in caplog.text
    assert "+998901234567" not in caplog.text
    assert "sqlstate=23514 constraint_name=ck_users_age table_name=users" in (
        caplog.text
    )
    [reported] = captured
    assert "secret@example.com" not in str(reported)
    assert "constraint_name=ck_users_age" in str(reported)
    assert reported.__cause__ is None
    assert reported.__traceback__ is not None


def test_unique_violation_log_line_omits_the_conflicting_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _make_app(lambda: IntegrityError("msg", None, DummyUnique()))  # type: ignore[arg-type]
    middleware.logger.addHandler(caplog.handler)
    caplog.set_level(logging.INFO)
    try:
        TestClient(app).get("/boom")
    finally:
        middleware.logger.removeHandler(caplog.handler)

    assert "sqlstate=23505" in caplog.text
    assert "test@example.com" not in caplog.text


def test_describe_integrity_error_reads_psycopg_diagnostics() -> None:
    class Diagnostics:
        sqlstate = "23505"
        constraint_name = "uq_users_email"
        table_name = "users"
        column_name = None

    class PsycopgUniqueViolation(Exception):
        diag = Diagnostics()

    error = IntegrityError("msg", None, PsycopgUniqueViolation("DETAIL: x"))

    assert middleware.describe_integrity_error(error) == (
        "sqlstate=23505 constraint_name=uq_users_email table_name=users"
    )


class DriverError(Exception):
    def __init__(self, sqlstate: str | None = None) -> None:
        super().__init__("invalid input for query argument $1: 'secret@example.com'")
        self.sqlstate = sqlstate


def _database_error(sqlstate: str | None = None, **options: bool) -> DBAPIError:
    return DBAPIError("SELECT 1", None, DriverError(sqlstate), **options)


def _wrapped_database_error() -> RuntimeError:
    error = RuntimeError("wrapped")
    error.__cause__ = _database_error()
    return error


@pytest.mark.parametrize(
    "error",
    [
        PoolTimeoutError("QueuePool limit of size 5 reached"),
        _database_error("08006"),
        _database_error("57P01"),
        _database_error("53300"),
        _database_error(connection_invalidated=True),
        OperationalError("connect", None, Exception("ConnectionRefusedError")),
    ],
    ids=["pool", "08006", "57P01", "53300", "invalidated", "connect"],
)
def test_a_database_outage_answers_503(error: Exception) -> None:
    resp = TestClient(_make_app(lambda: error)).get("/boom")

    assert (resp.status_code, resp.json()["code"]) == (503, "service_unavailable")


async def _query_an_unreachable_server() -> None:
    engine = create_async_engine("postgresql+asyncpg://u:p@127.0.0.1:1/d")
    event.listen(engine.sync_engine, "do_connect", connect_or_operational_error)
    async with AsyncSession(engine) as session:
        await SystemRepository().ping(session)


def test_an_outage_names_the_code_that_asked_the_database(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It has no traceback, and the frame that failed is always the connect
    listener's: only the caller tells one outage line from another."""
    app = _make_app(lambda: None)
    app.add_api_route("/query", _query_an_unreachable_server)

    with capture_logger(caplog, middleware.logger):
        response = TestClient(app).get("/query")

    assert response.status_code == 503
    [record] = [item for item in caplog.records if item.name == middleware.logger.name]
    assert not record.exc_info
    assert re.fullmatch(
        r"Database unavailable at /query: OperationalError driver=ConnectionRefusedError"
        r" at src/system/repositories\.py:\d+ \w+",
        record.getMessage(),
    )


@pytest.mark.parametrize(
    "error",
    [
        _database_error("28P01"),
        _database_error("3D000"),
        _database_error("57014"),
        InterfaceError("SELECT 1", None, DriverError()),
        TimeoutError("read timed out"),
        asyncio.TimeoutError(),
        OSError("connection refused"),
        SMTPTimeoutError("Timed out connecting to smtp"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_what_is_not_a_database_outage_answers_500(error: Exception) -> None:
    """A failed SMTP or HTTP call raises the same builtin classes as a lost
    connection, and a 503 would blame the database for it."""
    resp = TestClient(_make_app(lambda: error)).get("/boom")

    assert (resp.status_code, resp.json()["code"]) == (500, "internal_error")


@pytest.mark.parametrize(
    "factory",
    [
        _database_error,
        lambda: _database_error("08006"),
        lambda: ProgrammingError("SELECT 1", None, DriverError("42703")),
        _wrapped_database_error,
    ],
    ids=["refused value", "outage", "programming", "wrapped"],
)
def test_a_driver_error_reaches_logs_and_sentry_without_its_text(
    factory: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """asyncpg quotes the bound value in its own message, which hide_parameters
    does not touch."""
    captured: list[BaseException] = []
    monkeypatch.setattr(middleware.sentry_sdk, "capture_exception", captured.append)

    with capture_logger(caplog, middleware.logger):
        TestClient(_make_app(factory)).get("/boom")

    assert "driver=DriverError" in caplog.text
    assert "secret@example.com" not in caplog.text
    [reported] = captured
    assert "secret@example.com" not in str(reported)
    assert reported.__cause__ is None
    assert reported.__context__ is None


@pytest.mark.parametrize(
    "factory",
    [
        lambda: IntegrityError("msg", None, DummyUnique()),  # type: ignore[arg-type]
        lambda: _database_error("08006"),
        lambda: _database_error("42703"),
        lambda: RuntimeError("boom"),
    ],
    ids=["409", "503", "database 500", "unexpected 500"],
)
def test_the_error_middlewares_responses_carry_the_security_headers(
    factory: Any,
) -> None:
    """The headers middleware was the innermost one, so a response an outer
    middleware made went out without them."""
    resp = TestClient(_make_app(factory)).get("/boom")

    assert resp.status_code >= 400
    assert resp.headers["Content-Security-Policy"] == (
        middleware.STRICT_CONTENT_SECURITY_POLICY
    )
    for name, value in middleware.BASE_SECURITY_HEADERS.items():
        assert resp.headers[name] == value
