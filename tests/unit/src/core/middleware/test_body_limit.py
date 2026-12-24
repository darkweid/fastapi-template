import asyncio
from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Body, FastAPI, UploadFile
import httpx2
import pytest
from starlette.types import Receive, Scope, Send

from src.core import body_limit
from src.core.body_limit import (
    BODY_MAX_BYTES,
    LARGE_BODY_BYTES,
    LARGE_BODY_SLOTS,
    TOO_LARGE_MESSAGE,
    UPLOAD_SLOTS,
    BodyLimitMiddleware,
)
from src.main.config import config
from src.main.presentation import UPLOAD_PATHS, include_exceptions_handlers
from src.main.web import get_application

UPLOAD_MAX_BYTES = 3 * BODY_MAX_BYTES
TOO_LARGE = {"code": "payload_too_large", "message": TOO_LARGE_MESSAGE}
JSON = {"Content-Type": "application/json"}


def _client(app: FastAPI | BodyLimitMiddleware) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
    )


def _json_text(size: int) -> bytes:
    return b'"' + b"a" * (size - 2) + b'"'


async def _chunks(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), LARGE_BODY_BYTES):
        yield data[start : start + LARGE_BODY_BYTES]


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

    limited = BodyLimitMiddleware(
        unreachable, upload_paths=(), upload_max_bytes=UPLOAD_MAX_BYTES
    )
    async with _client(limited) as client:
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
    async with _client(app) as client:
        accepted = await client.post(
            "/items/1/file", files={"file": b"x" * (2 * BODY_MAX_BYTES)}
        )
        refused = await client.post(
            "/items/1/file", files={"file": b"x" * UPLOAD_MAX_BYTES}
        )

    assert accepted.json() == 2 * BODY_MAX_BYTES
    assert refused.status_code == 413
    assert refused.json() == TOO_LARGE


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
        self.running = 0
        self.failing = False

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.running += 1
        try:
            await self.opened.wait()
            if self.failing:
                raise RuntimeError("handler failed")
        finally:
            self.running -= 1
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})


async def _settle() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


@pytest.mark.parametrize("streamed", [False, True])
async def test_large_bodies_wait_for_a_slot(streamed: bool) -> None:
    gate = _Gate()
    limited = BodyLimitMiddleware(gate, upload_paths=(), upload_max_bytes=1)
    body = b"x" * (LARGE_BODY_BYTES + 1)
    async with _client(limited) as client:
        requests = [
            asyncio.create_task(
                client.post("/", content=_chunks(body) if streamed else body)
            )
            for _ in range(LARGE_BODY_SLOTS + 2)
        ]
        await _settle()
        running = gate.running
        gate.opened.set()
        responses = await asyncio.gather(*requests)

    assert running == LARGE_BODY_SLOTS
    assert {response.status_code for response in responses} == {204}


async def test_a_full_queue_answers_503_and_leaves_other_requests_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(body_limit, "SLOT_WAIT_SECONDS", 0.01)
    gate = _Gate()
    limited = BodyLimitMiddleware(
        gate, upload_paths=("/file",), upload_max_bytes=UPLOAD_MAX_BYTES
    )
    large = b"x" * (LARGE_BODY_BYTES + 1)
    async with _client(limited) as client:
        held = [
            asyncio.create_task(client.post("/", content=large))
            for _ in range(LARGE_BODY_SLOTS)
        ]
        await _settle()
        refused = await client.post("/", content=large)
        small = asyncio.create_task(client.post("/", content=b"x" * LARGE_BODY_BYTES))
        uploads = [
            asyncio.create_task(client.post("/file", files={"file": large}))
            for _ in range(UPLOAD_SLOTS)
        ]
        await _settle()
        running = gate.running
        refused_upload = await client.post("/file", files={"file": large})
        gate.opened.set()
        await asyncio.gather(*held, small, *uploads)

    assert running == LARGE_BODY_SLOTS + 1 + UPLOAD_SLOTS
    for response in (refused, refused_upload):
        assert response.status_code == 503
        assert response.json()["code"] == "service_unavailable"
        assert response.headers["Retry-After"] == "5"


async def test_a_failed_request_gives_its_slot_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(body_limit, "SLOT_WAIT_SECONDS", 0.01)
    gate = _Gate()
    gate.opened.set()
    gate.failing = True
    limited = BodyLimitMiddleware(gate, upload_paths=(), upload_max_bytes=1)
    large = b"x" * (LARGE_BODY_BYTES + 1)
    async with _client(limited) as client:
        for _ in range(LARGE_BODY_SLOTS):
            with pytest.raises(RuntimeError, match="handler failed"):
                await client.post("/", content=large)
        gate.failing = False
        response = await client.post("/", content=large)

    assert response.status_code == 204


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


def test_upload_paths_are_the_routes_that_take_a_file() -> None:
    """A route missing here refuses every file over the JSON cap; a stale entry
    matches nothing."""
    multipart = {
        path
        for path, operations in get_application().openapi()["paths"].items()
        for operation in operations.values()
        if "multipart/form-data" in operation.get("requestBody", {}).get("content", {})
    }

    assert set(UPLOAD_PATHS) == multipart
