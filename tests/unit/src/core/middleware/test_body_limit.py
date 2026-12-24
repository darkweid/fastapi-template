import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
import socket
from typing import Annotated

from fastapi import APIRouter, Body, FastAPI, UploadFile, routing
import httpx2
import pytest
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send
import uvicorn

from src.core import body_limit
from src.core.body_limit import (
    BODY_BUDGET_BYTES,
    BODY_MAX_BYTES,
    SMALL_BODY_BUDGET_BYTES,
    SMALL_BODY_BYTES,
    TOO_LARGE_MESSAGE,
    UPLOAD_SLOTS,
    BodyLimitMiddleware,
    ByteBudget,
)
from src.main.config import config
from src.main.presentation import UPLOAD_PATHS, include_exceptions_handlers
from src.main.web import get_application

UPLOAD_MAX_BYTES = 3 * BODY_MAX_BYTES
CHUNK_BYTES = 64 * 1024
TOO_LARGE = {"code": "payload_too_large", "message": TOO_LARGE_MESSAGE}
JSON = {"Content-Type": "application/json"}


def _client(app: ASGIApp) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    )


def _json_text(size: int) -> bytes:
    return b'"' + b"a" * (size - 2) + b'"'


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), CHUNK_BYTES):
        yield data[start : start + CHUNK_BYTES]


@pytest.fixture
def app() -> FastAPI:
    router = APIRouter()

    @router.post("/json")
    async def json_length(value: Annotated[str, Body()]) -> int:
        return len(value)

    @router.post("/items/{item_id}/file")
    async def upload(item_id: int, file: UploadFile) -> int:
        return len(await file.read())

    application = FastAPI()
    application.include_router(router)
    include_exceptions_handlers(application)
    application.add_middleware(
        BodyLimitMiddleware,
        upload_paths=("/items/{item_id}/file",),
        upload_max_bytes=UPLOAD_MAX_BYTES,
    )
    return application


async def test_a_body_of_exactly_the_cap_passes(app: FastAPI) -> None:
    body = _json_text(BODY_MAX_BYTES)
    async with _client(app) as client:
        declared = await client.post("/json", content=body, headers=JSON)
        streamed = await client.post("/json", content=_chunks(body), headers=JSON)

    assert declared.json() == streamed.json() == BODY_MAX_BYTES - 2


async def test_a_declared_length_over_the_cap_is_refused_unread() -> None:
    async def unreachable(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("the app was called")

    async with _client(_limited(unreachable)) as client:
        response = await client.post(
            "/json", content=_json_text(BODY_MAX_BYTES + 1), headers=JSON
        )

    assert response.status_code == 413
    assert response.json() == TOO_LARGE


async def test_a_streamed_body_over_the_cap_is_refused(app: FastAPI) -> None:
    """FastAPI answers 400 to any other exception raised while it reads a body."""
    async with _client(app) as client:
        response = await client.post(
            "/json", content=_chunks(_json_text(BODY_MAX_BYTES + 1)), headers=JSON
        )

    assert response.status_code == 413
    assert response.json() == TOO_LARGE


async def test_an_upload_may_exceed_the_json_cap_up_to_its_own(app: FastAPI) -> None:
    part = b'--x\r\nContent-Disposition: form-data; name="file"; filename="a"\r\n\r\n'
    async with _client(app) as client:
        accepted = await client.post(
            "/items/1/file", files={"file": b"x" * (2 * BODY_MAX_BYTES)}
        )
        refused = await client.post(
            "/items/1/file", files={"file": b"x" * UPLOAD_MAX_BYTES}
        )
        streamed = await client.post(
            "/items/1/file",
            content=_chunks(part + b"x" * UPLOAD_MAX_BYTES),
            headers={"Content-Type": "multipart/form-data; boundary=x"},
        )

    assert accepted.json() == 2 * BODY_MAX_BYTES
    for response in (refused, streamed):
        assert response.status_code == 413
        assert response.json() == TOO_LARGE


async def test_the_upload_cap_needs_both_the_path_and_a_multipart_body(
    app: FastAPI,
) -> None:
    """Either one alone would let anyone send a JSON route an upload-sized body."""
    async with _client(app) as client:
        elsewhere = await client.post("/json", files={"file": b"x" * BODY_MAX_BYTES})
        not_multipart = await client.post(
            "/items/1/file", content=_json_text(BODY_MAX_BYTES + 1), headers=JSON
        )

    assert elsewhere.status_code == 413
    assert not_multipart.status_code == 413


class _Gate:
    """An app that holds every request until it is opened."""

    def __init__(self) -> None:
        self.opened = asyncio.Event()
        self.bodies: list[bytes] = []
        self.running = 0
        self.failing = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        body = b""
        while True:
            message = await receive()
            body += message["body"]
            if not message["more_body"]:
                break
        self.bodies.append(body)
        self.running += 1
        try:
            await self.opened.wait()
            if self.failing:
                raise RuntimeError("handler failed")
        finally:
            self.running -= 1
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})


def _limited(app: ASGIApp) -> BodyLimitMiddleware:
    return BodyLimitMiddleware(
        app, upload_paths=("/file",), upload_max_bytes=UPLOAD_MAX_BYTES
    )


async def _settle() -> None:
    for _ in range(200):
        await asyncio.sleep(0)


def _assert_busy(response: httpx2.Response) -> None:
    assert response.status_code == 503
    assert response.json()["code"] == "service_unavailable"
    assert response.headers["Retry-After"] == "5"


@pytest.mark.parametrize(
    ("size", "budget"),
    [
        (BODY_BUDGET_BYTES // 8, BODY_BUDGET_BYTES),
        (SMALL_BODY_BYTES, SMALL_BODY_BUDGET_BYTES),
    ],
)
async def test_the_bodies_in_flight_stay_within_the_budget(
    size: int, budget: int
) -> None:
    gate = _Gate()
    fitting = budget // size
    body = b"x" * size
    async with _client(_limited(gate)) as client:
        requests = [
            asyncio.create_task(client.post("/", content=body))
            for _ in range(fitting + 2)
        ]
        await _settle()
        running = gate.running
        gate.opened.set()
        responses = await asyncio.gather(*requests)

    assert running == fitting
    assert {response.status_code for response in responses} == {204}
    assert gate.bodies == [body] * (fitting + 2)


async def test_large_bodies_and_uploads_hold_back_neither_small_ones_nor_each_other(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(body_limit, "WAIT_SECONDS", 0.01)
    gate = _Gate()
    large = b"x" * BODY_MAX_BYTES
    async with _client(_limited(gate)) as client:
        requests = [asyncio.create_task(client.post("/", content=large))]
        await _settle()
        refused = await client.post("/", content=b"x" * (SMALL_BODY_BYTES + 1))
        requests.append(
            asyncio.create_task(client.post("/", content=b"x" * SMALL_BODY_BYTES))
        )
        requests.append(asyncio.create_task(client.get("/")))
        requests.append(asyncio.create_task(client.post("/")))
        requests += [
            asyncio.create_task(client.post("/file", files={"file": b"x"}))
            for _ in range(UPLOAD_SLOTS)
        ]
        await _settle()
        running = gate.running
        refused_upload = await client.post("/file", files={"file": b"x"})
        gate.opened.set()
        responses = await asyncio.gather(*requests)

    assert running == len(requests)
    assert {response.status_code for response in responses} == {204}
    _assert_busy(refused)
    _assert_busy(refused_upload)


@pytest.mark.parametrize("path", ["/", "/file"])
async def test_a_failed_or_cancelled_request_gives_its_share_back(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(body_limit, "WAIT_SECONDS", 0.01)
    gate = _Gate()
    gate.failing = True
    headers = {"Content-Type": "multipart/form-data; boundary=x"}
    share = b"x" * BODY_BUDGET_BYTES
    at_once = UPLOAD_SLOTS if path == "/file" else 1

    async with _client(_limited(gate)) as client:

        async def post() -> httpx2.Response:
            return await client.post(path, content=share, headers=headers)

        cancelled = [asyncio.create_task(post()) for _ in range(at_once)]
        await _settle()
        _assert_busy(await post())
        for task in cancelled:
            task.cancel()
        await asyncio.wait(cancelled)

        gate.opened.set()
        for _ in range(at_once):
            with pytest.raises(RuntimeError, match="handler failed"):
                await post()
        gate.failing = False
        response = await post()

    assert response.status_code == 204


async def test_the_budget_is_first_come_first_served() -> None:
    """Otherwise a stream of smaller bodies would starve a large one."""
    budget = ByteBudget(10)
    await budget.acquire(6)
    large = asyncio.create_task(budget.acquire(10))
    await asyncio.sleep(0)
    small = asyncio.create_task(budget.acquire(1))
    await _settle()
    assert not large.done() and not small.done()

    budget.release(6)
    await large
    assert not small.done()
    budget.release(10)
    await small


async def test_a_cancelled_wait_lets_the_next_one_in() -> None:
    budget = ByteBudget(10)
    await budget.acquire(6)
    large = asyncio.create_task(budget.acquire(10))
    await asyncio.sleep(0)
    small = asyncio.create_task(budget.acquire(4))
    await asyncio.sleep(0)

    large.cancel()
    await asyncio.wait([large, small])

    assert large.cancelled()
    assert small.done() and not small.cancelled()


async def test_a_wait_cancelled_in_the_step_that_grants_it_loses_no_bytes() -> None:
    budget = ByteBudget(10)
    await budget.acquire(10)
    waiting = asyncio.create_task(budget.acquire(10))
    await asyncio.sleep(0)

    budget.release(10)
    waiting.cancel()
    await asyncio.wait([waiting])

    assert waiting.cancelled()
    await asyncio.wait_for(budget.acquire(10), timeout=1)


async def _exchange(
    app: ASGIApp, headers: dict[str, str], messages: list[Message], path: str = "/"
) -> list[Message]:
    """Drive the app with a client that goes silent after the messages."""
    sent: list[Message] = []

    async def receive() -> Message:
        if messages:
            return messages.pop(0)
        return await asyncio.Future()

    async def send(message: Message) -> None:
        sent.append(message)

    raw = [(name.encode(), value.encode()) for name, value in headers.items()]
    scope: Scope = {
        "type": "http",
        "method": "POST",
        "path": path,
        "query_string": b"",
        "headers": raw,
    }
    await app(scope, receive, send)
    return sent


@pytest.mark.parametrize(
    "headers",
    [{"transfer-encoding": "chunked"}, {"content-length": str(BODY_BUDGET_BYTES)}],
)
@pytest.mark.parametrize("ending", [[{"type": "http.disconnect"}], []])
async def test_a_cut_or_stalled_body_never_reaches_the_app(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    ending: list[Message],
) -> None:
    """A cut body can be valid by itself, and a stalled one holds its share."""
    monkeypatch.setattr(body_limit, "READ_SECONDS", 0.01)
    monkeypatch.setattr(body_limit, "WAIT_SECONDS", 0.01)
    gate = _Gate()
    gate.opened.set()
    limited = _limited(gate)

    sent = await _exchange(
        limited,
        headers,
        [{"type": "http.request", "body": b"{}", "more_body": True}, *ending],
    )

    assert gate.bodies == []
    assert sent[0]["status"] == 408
    async with _client(limited) as client:
        after = await client.post("/", content=b"x" * BODY_BUDGET_BYTES)
    assert after.status_code == 204


async def test_a_body_nothing_announces_is_capped() -> None:
    """HTTP/2 allows a body with neither length header."""
    messages: list[Message] = [
        {"type": "http.request", "body": b"x" * BODY_MAX_BYTES, "more_body": True},
        {"type": "http.request", "body": b"x", "more_body": False},
    ]

    with pytest.raises(StarletteHTTPException) as refused:
        await _exchange(_limited(_Gate()), {}, messages)

    assert refused.value.status_code == 413


async def test_a_stalled_upload_answers_408_and_frees_its_slot(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(body_limit, "UPLOAD_READ_SECONDS", 0.01)
    headers = {"content-type": "multipart/form-data; boundary=x"}
    start: Message = {"type": "http.request", "body": b"--x", "more_body": True}

    for _ in range(UPLOAD_SLOTS + 1):
        sent = await _exchange(app, headers, [start], path="/items/1/file")
        assert sent[0]["status"] == 408


async def test_the_upload_deadline_ends_with_the_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A handler that streams its answer goes on waiting for the client to leave."""
    monkeypatch.setattr(body_limit, "UPLOAD_READ_SECONDS", 0.01)
    waited = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await receive()
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(receive(), 0.05)
        waited.set()

    body: Message = {"type": "http.request", "body": b"--x--", "more_body": False}
    headers = {"content-type": "multipart/form-data; boundary=x"}
    await _exchange(_limited(app), headers, [body], path="/file")

    assert waited.is_set()


@pytest.mark.parametrize("path", ["/", "/file"])
async def test_work_after_the_answer_holds_no_share(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """A background task runs inside the app call, after the response."""
    monkeypatch.setattr(body_limit, "WAIT_SECONDS", 0.01)
    background = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})
        await background.wait()

    limited = _limited(app)
    headers = {
        "content-type": "multipart/form-data; boundary=x",
        "content-length": str(BODY_BUDGET_BYTES),
    }
    body = {"type": "http.request", "body": b"x", "more_body": False}
    requests = [
        asyncio.create_task(_exchange(limited, headers, [dict(body)], path=path))
        for _ in range(2 * UPLOAD_SLOTS)
    ]
    await asyncio.sleep(0.05)
    background.set()
    answers = await asyncio.gather(*requests)

    assert [sent[0]["status"] for sent in answers] == [204] * len(requests)


async def test_a_streamed_answer_holds_the_budget_only_until_it_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(body_limit, "WAIT_SECONDS", 0.01)
    finish = asyncio.Event()

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"a", "more_body": True})
        await finish.wait()
        await send({"type": "http.response.body", "body": b"b"})

    limited = _limited(app)
    headers = {"content-length": str(BODY_BUDGET_BYTES)}
    body = {"type": "http.request", "body": b"x", "more_body": False}
    requests = [
        asyncio.create_task(_exchange(limited, headers, [dict(body)])) for _ in range(3)
    ]
    await asyncio.sleep(0.05)
    finish.set()
    answers = await asyncio.gather(*requests)

    assert [sent[0]["status"] for sent in answers] == [200] * 3
    # Released once each: the budget is whole again, not larger.
    assert limited._budget._free == BODY_BUDGET_BYTES  # noqa: SLF001


@asynccontextmanager
async def _served(app: ASGIApp) -> AsyncIterator[int]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        # Clients that connect before the server has started wait in the backlog.
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_config=None))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            yield listener.getsockname()[1]
        finally:
            server.should_exit = True
            await serving


async def _raw_post(port: int, headers: str, body: bytes) -> bytes:
    """The answer to a request whose sender stays connected and goes silent."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(f"POST / HTTP/1.1\r\nHost: x\r\n{headers}\r\n\r\n".encode() + body)
    try:
        return await reader.readuntil(b"\r\n")
    finally:
        writer.close()


async def test_a_chunked_body_is_not_judged_by_its_content_length(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The server follows the chunks and leaves the length in the headers."""
    monkeypatch.setattr(body_limit, "READ_SECONDS", 0.2)
    gate = _Gate()
    gate.opened.set()
    both = "Content-Length: 1\r\nTransfer-Encoding: chunked"
    size = BODY_MAX_BYTES + 1
    async with _served(_limited(gate)) as port:
        over = await _raw_post(port, both, b"%x\r\n" % size + b"x" * size + b"\r\n")
        cut = await _raw_post(port, both, b"2\r\n{}\r\n")
        whole = await _raw_post(port, both, b"2\r\n{}\r\n0\r\n\r\n")

    assert b" 413 " in over
    assert b" 408 " in cut
    assert b" 204 " in whole
    assert gate.bodies == [b"{}"]


async def test_stalled_lengthless_senders_are_charged_before_they_are_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(body_limit, "WAIT_SECONDS", 0.1)
    monkeypatch.setattr(body_limit, "READ_SECONDS", 1.0)
    gate = _Gate()
    gate.opened.set()
    chunk = b"10000\r\n" + b"x" * 0x10000 + b"\r\n"
    async with _served(_limited(gate)) as port:
        stalled = [
            asyncio.create_task(
                _raw_post(port, "Transfer-Encoding: chunked", chunk * 4)
            )
            for _ in range(5)
        ]
        await asyncio.sleep(0.05)
        small = await _raw_post(port, "Content-Length: 2", b"{}")
        answers = await asyncio.gather(*stalled)
        after = await _raw_post(port, "Content-Length: 5000", b"x" * 5000)

    assert b" 204 " in small
    assert sorted(answer.split()[1] for answer in answers) == [b"408"] + [b"503"] * 4
    assert b" 204 " in after


async def test_the_app_still_sees_the_client_leave() -> None:
    seen: list[Message] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.extend([await receive(), await receive()])

    body = {"type": "http.request", "body": b"{}", "more_body": False}
    await _exchange(
        _limited(app), {"content-length": "2"}, [body, {"type": "http.disconnect"}]
    )

    assert seen == [body, {"type": "http.disconnect"}]


@pytest.mark.parametrize("streamed", [False, True])
async def test_the_refusal_is_readable_by_a_browser(
    monkeypatch: pytest.MonkeyPatch, streamed: bool
) -> None:
    """Outside CORS a browser hides the answer, and the client sees a network error."""
    origin = "https://front.example.com"
    monkeypatch.setattr(config.app, "CORS_ALLOWED_ORIGINS", [origin])
    body = _json_text(BODY_MAX_BYTES + 1)
    async with _client(get_application()) as client:
        response = await client.post(
            "/v1/users/auth/login",
            content=_chunks(body) if streamed else body,
            headers={**JSON, "Origin": origin},
        )

    assert response.status_code == 413
    assert response.json() == TOO_LARGE
    assert response.headers["Access-Control-Allow-Origin"] == origin
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Request-ID"]
    # "*" is a literal name on a request with credentials.
    assert "Retry-After" in response.headers["Access-Control-Expose-Headers"]


def _upload_paths(app: FastAPI) -> set[str | None]:
    # The OpenAPI schema drops the converter of `{name:path}` and hidden routes.
    # `iter_route_contexts` is internal to FastAPI: an ImportError or AttributeError
    # here after an upgrade is about the traversal only.
    return {
        context.path
        for context in routing.iter_route_contexts(app.routes)
        if isinstance(context.original_route, routing.APIRoute)
        and context.body_field is not None
        and context.body_field.field_info.media_type == "multipart/form-data"
    }


def test_upload_paths_are_the_routes_that_take_a_file(app: FastAPI) -> None:
    """A route missing here refuses every file over the JSON cap; a stale entry
    matches nothing."""

    @app.post("/files/{name:path}", include_in_schema=False)
    async def hidden(name: str, file: UploadFile) -> None: ...

    assert _upload_paths(app) == {"/items/{item_id}/file", "/files/{name:path}"}
    assert set(UPLOAD_PATHS) == _upload_paths(get_application())
