from typing import Final, cast

from fastapi import APIRouter, FastAPI
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from src.core.errors.exceptions import CoreException
from src.core.errors.handlers import (
    HandlerCallable,
    handle_core_exception,
    handle_http_exception,
    handle_request_validation_exception,
    handle_validation_error,
)
from src.event_log import routers as event_log_routers
from src.note import routers as note_routers
from src.system import routers as system_routers
from src.user import routers as user_routers

EXCEPTION_HANDLERS: tuple[tuple[type[Exception], HandlerCallable], ...] = (
    # Starlette resolves handlers over the exception's MRO, so this covers every
    # subclass.
    (CoreException, cast(HandlerCallable, handle_core_exception)),
    (
        RequestValidationError,
        cast(HandlerCallable, handle_request_validation_exception),
    ),
    (ValidationError, cast(HandlerCallable, handle_validation_error)),
    # FastAPI's HTTPException extends Starlette's: this covers the 401, 404 and
    # 405 both raise themselves.
    (StarletteHTTPException, cast(HandlerCallable, handle_http_exception)),
)

# Routes that take a file, as declared ("/v1/notes/{note_id}/files"): only here
# may a multipart body reach S3_MAX_UPLOAD_SIZE_BYTES.
UPLOAD_PATHS: Final[tuple[str, ...]] = ()


def include_routers(app: FastAPI) -> None:
    v1_router = APIRouter()
    v1_router.include_router(user_routers.router, prefix="/users", tags=["Users"])
    v1_router.include_router(note_routers.router, prefix="/notes", tags=["Notes"])
    v1_router.include_router(
        event_log_routers.router, prefix="/event-logs", tags=["Event log"]
    )

    app.include_router(v1_router, prefix="/v1")
    app.include_router(system_routers.router, tags=["System"])


def include_exceptions_handlers(app: FastAPI) -> None:
    """A project exception needs no entry: the generic handler serializes what its class
    declares."""
    for exception_type, handler in EXCEPTION_HANDLERS:
        app.add_exception_handler(exception_type, handler)
