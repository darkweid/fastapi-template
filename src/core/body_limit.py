"""A cap on every request body and a budget for all of them together.

FastAPI reads and parses a JSON body before any dependency runs, the rate limits
and the authentication included, and a hostile body takes up to about 100 times
its text in memory: every unknown field makes a validation error. The bodies in
flight are all parsed before the first of them is answered, so what a process
holds follows their sum. A body over its cap is refused, and the others wait
until their bytes fit into a budget.
"""

import asyncio
from collections import deque
from collections.abc import Callable, Iterable
from typing import Final

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.routing import compile_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.core.errors.codes import ErrorCode
from src.core.errors.handlers import format_error_response

# These numbers count on a proxy that buffers the request, as nginx does by default
# (proxy_request_buffering): without one, a client that sends slowly holds its share
# of the budget or its upload slot until the read deadline.
BODY_MAX_BYTES: Final = 1024 * 1024
# Body bytes handled at once per process, at least BODY_MAX_BYTES. Handlers that are
# slow to answer bodies of hundreds of KB exclude each other here: raise it for them,
# by about 100 times as much memory per process.
BODY_BUDGET_BYTES: Final = BODY_MAX_BYTES
# Bodies up to this size, such as a login, have a budget of their own: large ones
# never hold them back.
SMALL_BODY_BYTES: Final = 4 * 1024
SMALL_BODY_BUDGET_BYTES: Final = 512 * 1024
# Uploads handled at once per process. In memory: up to 4 x S3_MAX_UPLOAD_SIZE_BYTES
# (80 MB) once parsed, since only a file over 1 MB is spooled to disk, and up to
# twice that again while the handlers read their files whole.
UPLOAD_SLOTS: Final = 4
WAIT_SECONDS: Final = 5.0
# For the client to send the whole body.
READ_SECONDS: Final = 10.0
UPLOAD_READ_SECONDS: Final = 60.0
RETRY_AFTER_SECONDS: Final = 5

# The message nginx answers its own 413 with (infra/nginx/error_pages.inc).
TOO_LARGE_MESSAGE: Final = "Request body exceeds the maximum allowed size"
BUSY_MESSAGE: Final = "The service is busy. Please try again shortly."
INCOMPLETE_MESSAGE: Final = "The request body did not arrive in full"


class ByteBudget:
    """A semaphore counted in bytes, first come first served."""

    def __init__(self, size: int) -> None:
        self._free = size
        self._waiters: deque[tuple[int, asyncio.Future[None]]] = deque()

    async def acquire(self, size: int) -> None:
        if not self._waiters and size <= self._free:
            self._free -= size
            return
        granted: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiter = (size, granted)
        self._waiters.append(waiter)
        try:
            await granted
        except asyncio.CancelledError:
            if not granted.cancelled():
                # Granted in the same loop step that cancelled the wait.
                self.release(size)
            elif waiter in self._waiters:
                self._waiters.remove(waiter)
                self._grant()
            raise

    def release(self, size: int) -> None:
        self._free += size
        self._grant()

    def _grant(self) -> None:
        while self._waiters and self._waiters[0][0] <= self._free:
            size, granted = self._waiters.popleft()
            if not granted.cancelled():
                self._free -= size
                granted.set_result(None)


class BodyLimitMiddleware:
    """Refuse an oversized body and hold the others to a budget, before routing.

    The app gets a body only when it arrived in full. Its bytes go back to the
    budget when the response starts. A background task or a streamed answer then
    holds no budget, but keeps the parsed body in memory until it ends: slow
    work on a large body belongs in the task queue.

    `upload_paths` are paths as their routes declare them, parameters included.
    Only a multipart body gets `upload_max_bytes` there, unread: Starlette spools
    its files to disk, while any other body is held in memory whole.
    """

    def __init__(
        self, app: ASGIApp, *, upload_paths: Iterable[str], upload_max_bytes: int
    ) -> None:
        self.app = app
        self._upload_paths = [compile_path(path)[0] for path in upload_paths]
        self._upload_max_bytes = upload_max_bytes
        self._upload_slots = asyncio.Semaphore(UPLOAD_SLOTS)
        self._budget = ByteBudget(BODY_BUDGET_BYTES)
        self._small_budget = ByteBudget(SMALL_BODY_BUDGET_BYTES)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        size = _declared_length(headers)
        is_upload = self._is_upload(scope["path"], headers)
        limit = self._upload_max_bytes if is_upload else BODY_MAX_BYTES
        if size is not None and size > limit:
            await _too_large()(scope, receive, send)
        elif is_upload:
            await self._upload(scope, receive, send)
        elif size == 0:
            await self.app(scope, receive, send)
        elif size is None and "transfer-encoding" not in headers:
            # No body in HTTP/1.1, but HTTP/2 allows one that nothing announces.
            await self.app(scope, _capped(receive, limit), send)
        else:
            await self._budgeted(scope, receive, send, size)

    async def _budgeted(
        self, scope: Scope, receive: Receive, send: Send, declared: int | None
    ) -> None:
        # The server holds a body to the length it declares; an undeclared one is
        # charged for the most it can be until it has arrived.
        size = BODY_MAX_BYTES if declared is None else declared
        budget = self._small_budget if size <= SMALL_BODY_BYTES else self._budget
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                await budget.acquire(size)
        except TimeoutError:
            await _busy()(scope, receive, send)
            return
        release = _once(lambda: budget.release(size))
        try:
            body = await _read(receive, size)
            if body is None:
                await _incomplete()(scope, receive, send)
                return
            if len(body) > BODY_MAX_BYTES:
                await _too_large()(scope, receive, send)
                return
            excess, size = size - len(body), len(body)
            budget.release(excess)

            async def releasing_send(message: Message) -> None:
                if message["type"] == "http.response.start":
                    release()
                await send(message)

            await self.app(scope, _replayed(body, receive), releasing_send)
        finally:
            release()

    async def _upload(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                await self._upload_slots.acquire()
        except TimeoutError:
            await _busy()(scope, receive, send)
            return
        release = _once(self._upload_slots.release)

        async def releasing_send(message: Message) -> None:
            if message["type"] == "http.response.body" and not message.get("more_body"):
                release()
            await send(message)

        capped = _capped(receive, self._upload_max_bytes, UPLOAD_READ_SECONDS)
        try:
            await self.app(scope, capped, releasing_send)
        finally:
            release()

    def _is_upload(self, path: str, headers: Headers) -> bool:
        content_type = headers.get("content-type", "").partition(";")[0]
        return content_type.strip().lower() == "multipart/form-data" and any(
            pattern.match(path) for pattern in self._upload_paths
        )


def _declared_length(headers: Headers) -> int | None:
    """None also when the body is chunked: the server then ignores the length."""
    if "transfer-encoding" in headers:
        return None
    try:
        return int(headers["content-length"])
    except (KeyError, ValueError):
        return None


def _once(release: Callable[[], None]) -> Callable[[], None]:
    held = True

    def release_once() -> None:
        nonlocal held
        if held:
            held = False
            release()

    return release_once


async def _read(receive: Receive, limit: int) -> bytes | None:
    """The body, cut just past `limit` when it is longer; None when the client
    left or was too slow to send it."""
    body = bytearray()
    try:
        async with asyncio.timeout(READ_SECONDS):
            while len(body) <= limit:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return None
                body.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    break
    except TimeoutError:
        return None
    return bytes(body)


def _replayed(body: bytes, receive: Receive) -> Receive:
    """`receive` that gives the body already read, then goes on."""
    pending: Message | None = {
        "type": "http.request",
        "body": body,
        "more_body": False,
    }

    async def replay() -> Message:
        nonlocal pending
        if pending is None:
            return await receive()
        message, pending = pending, None
        return message

    return replay


def _capped(receive: Receive, limit: int, read_seconds: float | None = None) -> Receive:
    """`receive` that stops a body over the limit, or not in full by the deadline.

    FastAPI passes an HTTPException on; any other becomes a 400.
    """
    total = 0
    deadline = (
        None
        if read_seconds is None
        else asyncio.get_running_loop().time() + read_seconds
    )

    async def capped_receive() -> Message:
        nonlocal total, deadline
        try:
            async with asyncio.timeout_at(deadline):
                message = await receive()
        except TimeoutError:
            raise HTTPException(408, INCOMPLETE_MESSAGE) from None
        if message["type"] == "http.request":
            total += len(message.get("body", b""))
            if total > limit:
                raise HTTPException(413, TOO_LARGE_MESSAGE)
            if not message.get("more_body", False):
                # From here on `receive` waits for the client to leave.
                deadline = None
        return message

    return capped_receive


def _too_large() -> JSONResponse:
    return JSONResponse(
        status_code=413,
        content=format_error_response(ErrorCode.PAYLOAD_TOO_LARGE, TOO_LARGE_MESSAGE),
    )


def _busy() -> JSONResponse:
    return JSONResponse(
        status_code=503,
        content=format_error_response(ErrorCode.SERVICE_UNAVAILABLE, BUSY_MESSAGE),
        headers={"Retry-After": str(RETRY_AFTER_SECONDS)},
    )


def _incomplete() -> JSONResponse:
    """Sent to a client that left as well: without any response the middlewares
    around this one raise, and the error goes to Sentry."""
    return JSONResponse(
        status_code=408,
        content=format_error_response(ErrorCode.PROCESSING_ERROR, INCOMPLETE_MESSAGE),
        headers={"Connection": "close"},
    )
