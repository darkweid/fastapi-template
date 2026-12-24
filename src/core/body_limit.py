"""One cap on every request body, and a queue for the large ones.

FastAPI reads and parses a JSON body before any dependency runs, the rate limits
and the authentication included, and small JSON values take about 28 times their
text in memory. Without a cap one anonymous body can exhaust the process, and
without a queue several bodies under the cap can.
"""

import asyncio
from collections.abc import Iterable
from typing import Final

from starlette.datastructures import Headers
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse
from starlette.routing import compile_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from src.core.errors.codes import ErrorCode
from src.core.errors.handlers import format_error_response

BODY_MAX_BYTES: Final = 1024 * 1024
# A body up to this size never waits.
LARGE_BODY_BYTES: Final = 64 * 1024
# Handled at once per process. Uploads have slots of their own: a slow one must
# not hold back the JSON routes.
LARGE_BODY_SLOTS: Final = 2
UPLOAD_SLOTS: Final = 4
SLOT_WAIT_SECONDS: Final = 5.0
RETRY_AFTER_SECONDS: Final = 5

# The message nginx answers its own 413 with (infra/nginx/error_pages.inc).
TOO_LARGE_MESSAGE: Final = "Request body exceeds the maximum allowed size"
BUSY_MESSAGE: Final = "The service is busy. Please try again shortly."


class BodyLimitMiddleware:
    """Refuse an oversized body and queue the large ones, before routing.

    `upload_paths` are paths as their routes declare them, parameters included.
    Only a multipart body gets `upload_max_bytes` there: Starlette spools its
    files to disk, while any other body is held in memory whole.

    A slot is held until the response is sent, so an app served without nginx,
    which buffers a request before passing it on, lets slow clients hold them.
    """

    def __init__(
        self, app: ASGIApp, *, upload_paths: Iterable[str], upload_max_bytes: int
    ) -> None:
        self.app = app
        self._upload_paths = [compile_path(path)[0] for path in upload_paths]
        self._upload_max_bytes = upload_max_bytes
        self._slots = asyncio.Semaphore(LARGE_BODY_SLOTS)
        self._upload_slots = asyncio.Semaphore(UPLOAD_SLOTS)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = Headers(scope=scope)
        limit, slots = BODY_MAX_BYTES, self._slots
        if self._is_upload(scope["path"], headers):
            limit, slots = self._upload_max_bytes, self._upload_slots

        length = _declared_length(headers)
        if length is not None and length > limit:
            response = _refusal(413, ErrorCode.PAYLOAD_TOO_LARGE, TOO_LARGE_MESSAGE)
            await response(scope, receive, send)
            return

        capped = _capped(receive, limit)
        unknown_length = length is None and "transfer-encoding" in headers
        if not unknown_length and (length or 0) <= LARGE_BODY_BYTES:
            await self.app(scope, capped, send)
            return

        try:
            async with asyncio.timeout(SLOT_WAIT_SECONDS):
                await slots.acquire()
        except TimeoutError:
            response = _refusal(503, ErrorCode.SERVICE_UNAVAILABLE, BUSY_MESSAGE)
            response.headers["Retry-After"] = str(RETRY_AFTER_SECONDS)
            await response(scope, receive, send)
            return
        try:
            await self.app(scope, capped, send)
        finally:
            slots.release()

    def _is_upload(self, path: str, headers: Headers) -> bool:
        content_type = headers.get("content-type", "").partition(";")[0]
        return content_type.strip().lower() == "multipart/form-data" and any(
            pattern.match(path) for pattern in self._upload_paths
        )


def _declared_length(headers: Headers) -> int | None:
    try:
        return int(headers["content-length"])
    except (KeyError, ValueError):
        return None


def _capped(receive: Receive, limit: int) -> Receive:
    """`receive` that stops a body longer than the limit, whatever it declared."""
    total = 0

    async def capped_receive() -> Message:
        nonlocal total
        message = await receive()
        if message["type"] == "http.request":
            total += len(message.get("body", b""))
            if total > limit:
                # FastAPI passes an HTTPException on; any other becomes a 400.
                raise HTTPException(413, TOO_LARGE_MESSAGE)
        return message

    return capped_receive


def _refusal(status_code: int, code: ErrorCode, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code, content=format_error_response(code, message)
    )
