from dataclasses import dataclass
import logging
from pathlib import Path
import re
import sys
import time
import traceback

from fastapi import FastAPI
from fastapi.responses import JSONResponse
import sentry_sdk
from sqlalchemy.exc import (
    DBAPIError,
    IntegrityError,
    TimeoutError as PoolTimeoutError,
)
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from loggers import get_logger
from src.core.errors.codes import ErrorCode
from src.core.errors.describe import (
    describe_database_error,
    describe_integrity_error,
    is_database_outage,
    raised_at,
    reportable,
    sqlstate_of,
)
from src.core.errors.handlers import (
    UNEXPECTED_ERROR_DETAIL,
    format_error_response,
    logged_path,
)
from src.core.errors.scrubbed import scrubbed
from src.core.request_context import request_id_var, resolve_request_id

logger = get_logger(__name__)
timing_logger = get_logger("src.request.timing", plain_format=True)
STRICT_CONTENT_SECURITY_POLICY = "default-src 'self'; frame-ancestors 'none'"
DOCS_CONTENT_SECURITY_POLICY = (
    "default-src 'self'; "
    "base-uri 'self'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "connect-src 'self'; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "font-src 'self' data: https://cdn.jsdelivr.net"
)
BASE_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains; preload",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}
_DATABASE_LAYER = Path(__file__).parent / "database"
DOCS_PATHS = frozenset({"/openapi.json", "/redoc"})

# A handshake refused with a response is an HTTP answer under names of its own.
_RESPONSE_STARTS = frozenset({"http.response.start", "websocket.http.response.start"})
_FIRST_MESSAGES = _RESPONSE_STARTS | {"websocket.accept", "websocket.close"}

_LIFESPAN_FAILURES = {
    "lifespan.startup.failed": "The application failed to start",
    "lifespan.shutdown.failed": "The application failed to stop",
}


def _is_docs_route(path: str) -> bool:
    return path in DOCS_PATHS or path == "/docs" or path.startswith("/docs/")


def _get_content_security_policy(path: str) -> str:
    if _is_docs_route(path):
        return DOCS_CONTENT_SECURITY_POLICY
    return STRICT_CONTENT_SECURITY_POLICY


# The parts of a statement whose words are not its own: comments, literals, names.
_SQL_QUOTED = re.compile(r"""/\*.*?\*/|--[^\n]*|'[^']*'|"[^"]*\"""", re.DOTALL)
_SQL_DELETE = re.compile(r"\bDELETE\s+FROM\b", re.IGNORECASE)
_SQL_INSERT = re.compile(r"\bINSERT\s+INTO\b", re.IGNORECASE)


@dataclass(slots=True)
class PostgresqlErrorHandlingResult:
    response: JSONResponse
    send_to_sentry: bool
    is_server_error: bool


def _internal_error_response() -> JSONResponse:
    return JSONResponse(
        status_code=500,
        content=format_error_response(
            ErrorCode.INTERNAL_ERROR, UNEXPECTED_ERROR_DETAIL
        ),
    )


class _TrackedSend:
    """`send` that remembers whether the response, or the WebSocket, has begun."""

    def __init__(self, send: Send) -> None:
        self._send = send
        self.started = False

    async def __call__(self, message: Message) -> None:
        if message["type"] in _FIRST_MESSAGES:
            self.started = True
        await self._send(message)


class RequestTimingMiddleware:
    """
    Log how long each HTTP request took to its first byte.

    A stream and the background tasks run on after that. A WebSocket is not
    timed: its duration says how long the client stayed.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start_time = time.perf_counter()

        async def timed_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                _log_timing(scope, message["status"], time.perf_counter() - start_time)
            await send(message)

        await self.app(scope, receive, timed_send)


def _log_timing(scope: Scope, status_code: int, process_time: float) -> None:
    if process_time < 0.5:
        category, level = "[FAST]", timing_logger.info
    else:
        category = "[MODERATE]" if process_time < 2 else "[SLOW]"
        level = timing_logger.warning

    level(
        f"{category} {scope['method']} {logged_path(scope)} "
        f"|{process_time:.3f}s|{status_code}"
    )


class DatabaseErrorMiddleware:
    """
    Answer a database failure with 4xx, 503 or 500.

    Once the response has started the error goes on untouched: the server then
    closes the connection, which is how the client learns the body is cut, and
    Sentry's own ASGI wrapper reports it.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        tracked_send = _TrackedSend(send)
        try:
            await self.app(scope, receive, tracked_send)
        except (DBAPIError, PoolTimeoutError) as exc:
            if tracked_send.started:
                raise
            response = _answer_database_error(exc, logged_path(scope))
            await response(scope, receive, send)


def _answer_database_error(
    exc: DBAPIError | PoolTimeoutError, path: str
) -> JSONResponse:
    if isinstance(exc, IntegrityError):
        handled_result = handle_postgresql_error(exc)
        summary = describe_integrity_error(exc)
        log_message = f"Integrity error at {path}: {summary}"
        if handled_result.is_server_error:
            logger.error(log_message, exc_info=scrubbed(summary, exc))
        else:
            logger.info(log_message)
        if handled_result.send_to_sentry:
            sentry_sdk.capture_exception(scrubbed(summary, exc))
        return handled_result.response

    summary = describe_database_error(exc)
    failure = scrubbed(summary, exc)
    sentry_sdk.capture_exception(failure)
    if is_database_outage(exc):
        # No traceback: an outage fails every request. The innermost frame is
        # always the connect listener's or the repository base's.
        place = raised_at(exc, above=_DATABASE_LAYER)
        logger.error(f"Database unavailable at {path}: {summary}{place}")
        return JSONResponse(
            status_code=503,
            content=format_error_response(
                ErrorCode.SERVICE_UNAVAILABLE,
                "Database is temporarily unavailable. Please try again later.",
            ),
        )
    logger.error(f"Database error at {path}: {summary}", exc_info=failure)
    return _internal_error_response()


class UnexpectedErrorMiddleware:
    """Answer 500 to whatever nothing else handled, unless the response has
    started: see `DatabaseErrorMiddleware`."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        tracked_send = _TrackedSend(send)
        try:
            await self.app(scope, receive, tracked_send)
        except Exception as exc:
            if tracked_send.started:
                raise
            failure = reportable(exc)
            logger.error(
                "Unexpected error at %s: %s",
                logged_path(scope),
                failure,
                exc_info=failure,
            )
            sentry_sdk.capture_exception(failure)
            await _internal_error_response()(scope, receive, send)


class SecurityHeadersMiddleware:
    """Add the security headers a response does not set itself, a refused
    WebSocket handshake included."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] in _RESPONSE_STARTS:
                message.setdefault("headers", [])
                headers = MutableHeaders(scope=message)
                for name, value in BASE_SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
                headers.setdefault(
                    "Content-Security-Policy",
                    _get_content_security_policy(scope["path"]),
                )
            await send(message)

        await self.app(scope, receive, send_with_headers)


class RequestIdMiddleware:
    """
    Hold the request id for as long as the request runs, its stream, background
    tasks or WebSocket session included, and answer it in `X-Request-ID`.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        resolved_id = resolve_request_id(Headers(scope=scope).get("x-request-id"))

        async def send_with_id(message: Message) -> None:
            if (
                message["type"] in _RESPONSE_STARTS
                or message["type"] == "websocket.accept"
            ):
                message.setdefault("headers", [])
                MutableHeaders(scope=message)["X-Request-ID"] = resolved_id
            await send(message)

        token = request_id_var.set(resolved_id)
        await self.app(scope, receive, send_with_id)
        # Not in a `finally`: the server and Sentry record what escapes from here
        # after this frame is gone, and the request's task ends right after.
        request_id_var.reset(token)


class LifespanErrorMiddleware:
    """
    Log a failed start or stop with its traceback, whichever step raised.

    The router hands the server the traceback as text, and the server logs it as
    a message: one escaped line that no filter recognizes an error in. The text is
    dropped only when it has been logged here. The error still goes on to Sentry.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            await self.app(scope, receive, send)
            return

        async def send_logged(message: Message) -> None:
            # Sent from the router's `except` block, before it raises again.
            error = sys.exception()
            if error is not None and message["type"] in _LIFESPAN_FAILURES:
                failure = reportable(error)
                text = ""
                if logger.isEnabledFor(logging.ERROR):
                    logger.error(_LIFESPAN_FAILURES[message["type"]], exc_info=failure)
                else:
                    text = "".join(traceback.format_exception(failure))
                message = {**message, "message": text}
            await send(message)

        await self.app(scope, receive, send_logged)


def register_middlewares(app: FastAPI) -> None:
    """
    Add the middlewares innermost first.

    Timing wraps the error middlewares, so an answer they make is timed too. The
    security headers wrap them for the same reason, and the request id wraps
    everything that logs.
    """
    app.add_middleware(DatabaseErrorMiddleware)
    app.add_middleware(UnexpectedErrorMiddleware)
    app.add_middleware(RequestTimingMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(LifespanErrorMiddleware)


def handle_postgresql_error(
    error: IntegrityError,
) -> PostgresqlErrorHandlingResult:
    """
    Map a PostgreSQL IntegrityError onto a response, a Sentry flag and a log severity.

    A unique violation answers 409, which on registration tells a caller that
    an address is already taken. That is a deliberate trade: registration is the
    one route that tells, and a client that cannot distinguish "already
    registered" from a generic failure sends the user in circles. Login, resend
    and password reset answer the same either way. The conflicting value itself
    is never echoed back — the DB DETAIL can carry someone else's data (an
    email, a phone number), so only the status and code are client-facing.

    Everything else (check and exclusion violations, NOT NULL, unknown states)
    is a bug in the application rather than bad input: it answers 500 and goes
    to Sentry.
    """
    sqlstate = sqlstate_of(error)
    statement = _SQL_QUOTED.sub(" ", error.statement or "")
    deletes = _SQL_DELETE.search(statement) is not None
    inserts = _SQL_INSERT.search(statement) is not None

    if sqlstate == "23505":  # UniqueViolation
        return PostgresqlErrorHandlingResult(
            response=JSONResponse(
                status_code=409,
                content=format_error_response(
                    ErrorCode.ALREADY_EXISTS, "Resource already exists."
                ),
            ),
            send_to_sentry=False,
            is_server_error=False,
        )
    # One SQLSTATE covers both ends of a foreign key, and only the server's text,
    # which is localized, tells them apart, so the statement decides. A RESTRICT
    # key has a state of its own.
    if sqlstate == "23001" or (sqlstate == "23503" and deletes and not inserts):
        return PostgresqlErrorHandlingResult(
            response=JSONResponse(
                status_code=409,
                content=format_error_response(
                    ErrorCode.IN_USE, "Resource is still in use."
                ),
            ),
            send_to_sentry=False,
            is_server_error=False,
        )
    if sqlstate == "23503":  # ForeignKeyViolation
        # A deferred key fails at COMMIT, which has no statement, and one that
        # moves rows (WITH ... DELETE ... INSERT) may have failed at either end.
        unknown_end = not statement or (deletes and inserts)
        return PostgresqlErrorHandlingResult(
            response=JSONResponse(
                status_code=400,
                content=format_error_response(
                    ErrorCode.INVALID_REFERENCE,
                    (
                        "Referenced resource does not exist or is still in use."
                        if unknown_end
                        else "Referenced resource does not exist."
                    ),
                ),
            ),
            send_to_sentry=False,
            is_server_error=False,
        )
    return PostgresqlErrorHandlingResult(
        response=_internal_error_response(),
        send_to_sentry=True,
        is_server_error=True,
    )
