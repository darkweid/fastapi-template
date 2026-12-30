import asyncio
from collections.abc import AsyncIterator
import logging
from typing import Annotated, Any
from unittest.mock import Mock

from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    Response,
    WebSocket,
    WebSocketException,
)
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
import pytest
from sqlalchemy.exc import DBAPIError, OperationalError
from starlette.testclient import WebSocketDenialResponse
from starlette.types import Message, Receive, Scope, Send
from starlette.websockets import WebSocketDisconnect

from src.core import middleware
from src.main.presentation import include_exceptions_handlers
from tests.helpers.logs import capture_logger

ERRORS = [RuntimeError("boom"), DBAPIError("SELECT 1", None, ValueError("boom"))]
REQUEST_ID = "caller-id"


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> Mock:
    capture = Mock()
    monkeypatch.setattr(middleware.sentry_sdk, "capture_exception", capture)
    return capture


def _app() -> FastAPI:
    app = FastAPI()
    middleware.register_middlewares(app)
    include_exceptions_handlers(app)
    return app


def _http_scope(path: str = "/", **values: Any) -> Scope:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
        **values,
    }


async def _call(app: Any, scope: Scope) -> tuple[list[Message], Exception | None]:
    """Everything the server was sent, and what the application raised."""
    sent: list[Message] = []
    requested = False

    async def receive() -> Message:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        # The client stays: nothing after the request until the response is over.
        raise AssertionError("the server was asked for more than the request")

    async def send(message: Message) -> None:
        sent.append(message)

    try:
        await app(scope, receive, send)
    except Exception as error:
        return sent, error
    return sent, None


@pytest.mark.parametrize("error", ERRORS, ids=lambda error: type(error).__name__)
async def test_a_response_that_breaks_is_never_completed(
    error: Exception, captured: Mock
) -> None:
    """A final empty chunk would tell the client that a cut download is whole."""

    async def broken(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})
        raise error

    app = FastAPI()
    middleware.register_middlewares(app)
    app.mount("/broken", broken)

    sent, raised = await _call(app, _http_scope("/broken/"))

    assert raised is error
    assert [message["type"] for message in sent] == [
        "http.response.start",
        "http.response.body",
    ]
    assert all(message.get("more_body", True) for message in sent)
    # The error goes on to Sentry's own wrapper, which would make it a second report.
    captured.assert_not_called()


@pytest.mark.parametrize(
    ("error", "status"),
    [
        (RuntimeError("boom"), 500),
        (OperationalError("SELECT 1", None, Exception()), 503),
    ],
    ids=["500", "503"],
)
def test_an_answer_of_the_error_middlewares_is_timed(
    error: Exception, status: int, captured: Mock, caplog: pytest.LogCaptureFixture
) -> None:
    app = _app()

    @app.get("/boom")
    async def boom() -> None:
        raise error

    with capture_logger(caplog, middleware.timing_logger):
        response = TestClient(app).get("/boom", headers={"X-Request-ID": REQUEST_ID})

    assert response.status_code == status
    captured.assert_called_once()
    [record] = [r for r in caplog.records if r.name == middleware.timing_logger.name]
    assert record.getMessage().endswith(f"|{status}")
    assert "GET /boom" in record.getMessage()
    assert record.request_id == REQUEST_ID


def test_the_request_id_reaches_the_handler_the_stream_and_the_background_task(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = _app()

    def log(place: str) -> None:
        middleware.logger.info(place)

    async def body() -> AsyncIterator[bytes]:
        log("stream")
        yield b"x"

    @app.get("/")
    def endpoint(tasks: BackgroundTasks) -> StreamingResponse:
        log("handler")
        tasks.add_task(log, "task")
        return StreamingResponse(body(), background=tasks)

    with capture_logger(caplog, middleware.logger):
        TestClient(app).get("/", headers={"X-Request-ID": REQUEST_ID})

    records = [r for r in caplog.records if r.name == middleware.logger.name]
    assert {r.getMessage(): r.request_id for r in records} == {
        "handler": REQUEST_ID,
        "stream": REQUEST_ID,
        "task": REQUEST_ID,
    }


async def test_the_request_id_is_dropped_when_the_request_ends() -> None:
    # Called in the test's own task: a client's thread has a context of its own.
    scope = _http_scope(headers=[(b"x-request-id", REQUEST_ID.encode())])

    await _call(_app(), scope)

    assert middleware.request_id_var.get() is None


async def test_the_request_id_outlives_an_error_the_server_still_has_to_log() -> None:
    async def fail(scope: Scope, receive: Receive, send: Send) -> None:
        raise RuntimeError("late")

    async def serve() -> str | None:
        _, raised = await _call(middleware.RequestIdMiddleware(fail), scope)
        assert isinstance(raised, RuntimeError)
        return middleware.request_id_var.get()

    scope = _http_scope("/", headers=[(b"x-request-id", REQUEST_ID.encode())])

    # A task of its own, as the server gives every request.
    assert await asyncio.create_task(serve()) == REQUEST_ID
    assert middleware.request_id_var.get() is None


async def test_a_socket_closed_before_accept_gets_no_response(captured: Mock) -> None:
    """The close is the answer: a response sent after it breaks the protocol."""
    error = RuntimeError("boom")

    async def closed(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "websocket.close"})
        raise error

    app = FastAPI()
    middleware.register_middlewares(app)
    app.mount("/closed", closed)

    sent, raised = await _call(app, _http_scope("/closed/", type="websocket"))

    assert raised is error
    assert [message["type"] for message in sent] == ["websocket.close"]
    captured.assert_not_called()


async def test_a_path_or_query_the_client_mangled_is_still_answered_and_timed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`request.url` raises on a query that is not UTF-8, and a decoded `%0A` in a
    path would start a log line of the client's own."""
    app = _app()
    path = "/x\nFAKE \x1b[31m"

    @app.get("/{anything}")
    async def endpoint() -> None:
        return None

    with capture_logger(caplog, middleware.timing_logger):
        sent, raised = await _call(app, _http_scope(path, query_string=b"\xff"))

    assert raised is None
    assert sent[0]["status"] == 200
    assert "GET /x%0AFAKE%20%1B%5B31m |" in caplog.text


def test_a_response_keeps_its_own_headers_and_an_empty_one_stays_empty() -> None:
    app = _app()

    @app.get("/")
    async def endpoint() -> Response:
        return Response(status_code=304, headers={"X-Frame-Options": "SAMEORIGIN"})

    response = TestClient(app).get("/")

    assert (response.status_code, response.content) == (304, b"")
    assert response.headers.get_list("x-frame-options") == ["SAMEORIGIN"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def _failed_start(message: str) -> Message:
    return {"type": "lifespan.startup.failed", "message": message}


async def _start(error: Exception | None) -> list[Message]:
    """What the server is sent by an application that reports a failed start."""
    sent: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        try:
            if error is not None:
                raise error
        except Exception:
            await send(_failed_start("raw text"))
            raise
        await send(_failed_start("raw text"))

    async def receive() -> Message:
        return {"type": "lifespan.startup"}

    async def send(message: Message) -> None:
        sent.append(message)

    try:
        await middleware.LifespanErrorMiddleware(app)(
            {"type": "lifespan"}, receive, send
        )
    except Exception as raised:
        assert raised is error
    return sent


async def test_a_failed_start_is_logged_here_and_not_by_the_server(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with capture_logger(caplog, middleware.logger):
        sent = await _start(RuntimeError("boom"))

    [record] = caplog.records
    assert record.getMessage() == "The application failed to start"
    assert "RuntimeError: boom" in caplog.text
    assert sent == [_failed_start("")]


async def test_a_failed_start_this_log_does_not_print_is_left_to_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(middleware.logger, "disabled", True)

    [plain] = await _start(RuntimeError("boom"))
    [scrubbed] = await _start(DBAPIError("SELECT 1", None, ValueError("row value")))

    assert "RuntimeError: boom" in plain["message"]
    assert "DBAPIError driver=ValueError" in scrubbed["message"]
    assert "row value" not in scrubbed["message"]


async def test_a_failure_sent_without_an_error_keeps_its_text() -> None:
    assert await _start(None) == [_failed_start("raw text")]


async def test_the_lifespan_passes_untouched() -> None:
    seen: list[tuple[Scope, Receive, Send]] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append((scope, receive, send))

    async def receive() -> Message:
        return {"type": "lifespan.startup"}

    async def send(message: Message) -> None:
        return None

    scope: Scope = {"type": "lifespan"}
    for wrapped in (
        middleware.DatabaseErrorMiddleware,
        middleware.UnexpectedErrorMiddleware,
        middleware.RequestTimingMiddleware,
        middleware.SecurityHeadersMiddleware,
        middleware.RequestIdMiddleware,
    ):
        await wrapped(app)(scope, receive, send)

    assert seen == [(scope, receive, send)] * 5


def _socket_app(error: Exception | None, *, accept: bool) -> FastAPI:
    app = _app()

    async def dependency() -> None:
        if error is not None and not accept:
            raise error

    @app.websocket("/ws")
    async def endpoint(
        websocket: WebSocket, _: Annotated[None, Depends(dependency)]
    ) -> None:
        await websocket.accept(headers=[(b"x-own", b"1")])
        middleware.logger.info("connected")
        if error is not None:
            raise error
        await websocket.close()

    return app


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (RuntimeError("boom"), 500, "internal_error"),
        (OperationalError("SELECT 1", None, Exception()), 503, "service_unavailable"),
    ],
    ids=["500", "503"],
)
def test_a_handshake_that_fails_is_answered_like_a_request(
    error: Exception, status: int, code: str, captured: Mock
) -> None:
    client = TestClient(_socket_app(error, accept=False))

    with pytest.raises(WebSocketDenialResponse) as refused:
        with client.websocket_connect("/ws", headers={"X-Request-ID": REQUEST_ID}):
            pass

    assert (refused.value.status_code, refused.value.json()["code"]) == (status, code)
    assert refused.value.headers["X-Request-ID"] == REQUEST_ID
    for name, value in middleware.BASE_SECURITY_HEADERS.items():
        assert refused.value.headers[name] == value
    captured.assert_called_once()


def test_a_closed_handshake_stays_a_plain_refusal(captured: Mock) -> None:
    client = TestClient(_socket_app(WebSocketException(1008), accept=False))

    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/ws"):
            pass

    assert refused.value.code == 1008
    captured.assert_not_called()


def test_an_open_websocket_carries_the_request_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = TestClient(_socket_app(None, accept=True))

    with capture_logger(caplog, middleware.logger):
        with client.websocket_connect(
            "/ws", headers={"X-Request-ID": REQUEST_ID}
        ) as websocket:
            accepted = dict(websocket.extra_headers or [])

    assert accepted == {b"x-own": b"1", b"x-request-id": REQUEST_ID.encode()}
    [record] = [r for r in caplog.records if r.getMessage() == "connected"]
    assert (record.levelno, record.request_id) == (logging.INFO, REQUEST_ID)


@pytest.mark.parametrize("error", ERRORS, ids=lambda error: type(error).__name__)
def test_an_error_on_an_open_websocket_goes_on_to_the_server(
    error: Exception, captured: Mock
) -> None:
    client = TestClient(_socket_app(error, accept=True))

    with pytest.raises(type(error)):
        with client.websocket_connect("/ws") as websocket:
            websocket.receive_text()

    captured.assert_not_called()
