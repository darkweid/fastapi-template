from collections.abc import Awaitable, Callable, Iterable
from itertools import islice
from typing import Any, Final
from urllib.parse import quote

from fastapi import Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.utils import is_body_allowed_for_status_code
from pydantic import ValidationError
import sentry_sdk
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import Scope

from loggers import get_logger
from src.core.errors.codes import ErrorCode
from src.core.errors.describe import describe_validation_error, reportable, scrub
from src.core.errors.exceptions import CoreException, InfrastructureException

response_logger = get_logger("app.request.error_response", plain_format=True)

HandlerCallable = Callable[[Request, Exception], Awaitable[Response]]

_HTTP_STATUS_TO_ERROR_CODE = {
    401: ErrorCode.UNAUTHORIZED,
    403: ErrorCode.FORBIDDEN,
    404: ErrorCode.NOT_FOUND,
    405: ErrorCode.METHOD_NOT_ALLOWED,
    413: ErrorCode.PAYLOAD_TOO_LARGE,
    429: ErrorCode.RATE_LIMITED,
}

UNEXPECTED_ERROR_DETAIL: Final = "Unexpected error"

# Every unknown key and every bad item of a body makes an error of its own.
MAX_ANSWERED_ERRORS: Final = 100


def format_error_response(code: ErrorCode, message: str | None) -> dict[str, Any]:
    """Build the flat error body every response follows: {"code", "message"}."""
    return {
        "code": code,
        "message": message or "No additional details available",
    }


def logged_path(scope: Scope) -> str:
    # Not `request.url.path`: that property decodes the query string and raises on
    # one that is not UTF-8. Quoted again, or `%0A` in a path starts a log line.
    return quote(scope["path"], safe="/:@!$&'()*+,;=~", errors="replace")


def format_log_message(
    request: Request,
    error_type: str,
    message: str | None,
    additional_info: dict[str, Any] | None = None,
    include_request_path: bool = False,
) -> str:
    """Compose the one-line record an error handler logs.

    `additional_info` is log-only context and never reaches the response body,
    which is why internals may go in there and nowhere else.
    """
    raw_msg = message or "No additional details available"
    msg = " ".join(raw_msg.split())
    if len(msg) > 500:
        msg = msg[:497] + "..."

    et = (error_type or "").strip()
    err = (et[:1].upper() + et[1:]) if et else "Error"

    log_msg = f"[{err}] {msg}"

    if include_request_path:
        # A WebSocket scope has no method.
        method = request.scope.get("method", "WEBSOCKET")
        log_msg = f"[{err}] {method} {logged_path(request.scope)} | {msg}"

    if additional_info:
        sensitive = (
            "authorization",
            "token",
            "password",
            "secret",
            "api_key",
            "api-key",
        )

        def mask(k: str, v: Any) -> str:
            # Substring: `refresh_token` and `new_password` are secrets too.
            key = k.lower()
            if any(part in key for part in sensitive):
                return "***"
            return repr(reportable(v) if isinstance(v, BaseException) else v)

        additional_str = ", ".join(
            f"{k}={mask(k, additional_info[k])}" for k in sorted(additional_info)
        )
        log_msg = f"{log_msg} | Additional info: {additional_str}"

    return log_msg


async def handle_core_exception(request: Request, exc: CoreException) -> JSONResponse:
    """The message of an InfrastructureException names settings and providers, so
    it goes to the log and Sentry and the client gets a fixed text."""
    log_message = format_log_message(
        request, exc.error_code, exc.message, exc.additional_info
    )
    # A probe answers a 503 per poll.
    is_fault = exc.status_code >= 500 and exc.status_code != 503
    failure = reportable(exc) if is_fault or exc.capture_to_sentry else None
    getattr(response_logger, exc.log_level)(
        log_message, exc_info=failure if is_fault else None
    )
    if exc.capture_to_sentry:
        sentry_sdk.capture_exception(failure)
    message = (
        UNEXPECTED_ERROR_DETAIL
        if isinstance(exc, InfrastructureException)
        else exc.message
    )
    headers = exc.response_headers()
    return JSONResponse(
        status_code=exc.status_code,
        content=format_error_response(exc.error_code, message) | exc.body_extras(),
        headers=headers or None,
    )


async def handle_http_exception(
    request: Request,
    exc: StarletteHTTPException,
) -> Response:
    """Translate framework-raised HTTPExceptions onto the error contract.

    FastAPI's security utilities and Starlette's router raise bare
    HTTPExceptions (missing credentials -> 401, unmatched path -> 404,
    wrong method -> 405); without this handler they would answer
    Starlette's default {"detail": ...} body and break the contract.
    """
    if not is_body_allowed_for_status_code(exc.status_code):
        return Response(status_code=exc.status_code, headers=exc.headers or None)
    code = _HTTP_STATUS_TO_ERROR_CODE.get(
        exc.status_code,
        (
            ErrorCode.INTERNAL_ERROR
            if exc.status_code >= 500
            else ErrorCode.PROCESSING_ERROR
        ),
    )
    message = exc.detail if isinstance(exc.detail, str) else None
    log_message = format_log_message(request, code, message, include_request_path=True)
    if exc.status_code >= 500:
        response_logger.error(log_message, exc_info=reportable(exc))
    else:
        response_logger.debug(log_message)
    return JSONResponse(
        status_code=exc.status_code,
        content=format_error_response(code, message),
        headers=exc.headers or None,
    )


def _format_validation_errors(
    errors: Iterable[dict[str, Any]],
) -> list[dict[str, str]]:
    """The first `MAX_ANSWERED_ERRORS` errors, never their `input`: it can be the
    whole body, and each copy of it costs as much memory again."""
    formatted = []
    for error in islice(errors, MAX_ANSWERED_ERRORS):
        loc = tuple(error.get("loc", ()))
        # Only FastAPI's leading "body" prefix is dropped; any other segment
        # named "body" (e.g. a field literally called "body") is kept verbatim.
        if loc and loc[0] == "body":
            loc = loc[1:]
        location = [str(part) for part in loc]
        formatted.append(
            {
                "field": ".".join(location) or "body",
                "message": str(error.get("msg", "Invalid value")),
            }
        )
    return formatted


async def handle_request_validation_exception(
    request: Request,
    exc: RequestValidationError,
) -> JSONResponse:
    safe_errors = _format_validation_errors(exc.errors())
    log_message = format_log_message(
        request,
        ErrorCode.VALIDATION_ERROR,
        str(safe_errors),
        include_request_path=True,
    )
    response_logger.debug(log_message)
    return JSONResponse(
        status_code=422,
        content=format_error_response(
            ErrorCode.VALIDATION_ERROR, "Request validation failed"
        )
        | {"errors": safe_errors},
    )


async def handle_validation_error(
    request: Request,
    exc: ValidationError,
) -> JSONResponse:
    summary = describe_validation_error(exc)
    log_message = format_log_message(
        request,
        ErrorCode.INTERNAL_ERROR,
        summary,
        include_request_path=True,
    )
    failure = scrub(exc)
    response_logger.error(log_message, exc_info=failure)
    sentry_sdk.capture_exception(failure)
    return JSONResponse(
        status_code=500,
        content=format_error_response(
            ErrorCode.INTERNAL_ERROR, UNEXPECTED_ERROR_DETAIL
        ),
    )
