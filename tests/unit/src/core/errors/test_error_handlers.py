from collections.abc import Iterator
import json
import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
import pytest
from redis.exceptions import RedisError
import sentry_sdk
from starlette.types import Message

import src.core.auth.errors  # noqa: F401 - register domain subclasses for the walk; every new domain errors module must be imported here the same way
from src.core.auth.errors import RefreshTokenReuseError
from src.core.errors import exceptions as exc, handlers
from src.core.errors.codes import ErrorCode
from src.core.errors.handlers import (
    handle_core_exception,
    handle_request_validation_exception,
    handle_validation_error,
)
from src.main.presentation import include_exceptions_handlers
import src.user.auth.errors  # noqa: F401 - register domain subclasses for the walk; every new domain errors module must be imported here the same way


class SampleModel(BaseModel):
    field: int


def make_request(headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "http_version": "1.1",
        "scheme": "http",
        "path": "/v1/resource",
        "root_path": "",
        "raw_path": b"/v1/resource",
        "query_string": b"",
        "asgi": {"version": "3.0"},
        "headers": headers or [],
        "client": ("127.0.0.1", 8000),
        "server": ("testserver", 80),
    }
    return Request(scope)


def make_request_validation_error() -> RequestValidationError:
    return RequestValidationError(
        [
            {
                "loc": ("body", "field"),
                "msg": "value is not a valid integer",
                "type": "type_error.integer",
            }
        ]
    )


def make_pydantic_error() -> ValidationError:
    try:
        SampleModel.model_validate({"field": "bad"})
    except ValidationError as error:
        return error
    raise AssertionError("expected ValidationError")


@pytest.fixture(autouse=True)
def _patch_response_logger(monkeypatch: pytest.MonkeyPatch) -> logging.Logger:
    logger = logging.getLogger("response_logger_test")
    logger.handlers = []
    logger.setLevel(logging.DEBUG)
    logger.propagate = True
    monkeypatch.setattr(handlers, "response_logger", logger)
    return logger


def test_format_log_message_masks_sensitive_data() -> None:
    request = make_request()

    message = handlers.format_log_message(
        request,
        "unauthorized",
        "token leaked",
        {"token": "secret", "note": "safe"},
        include_request_path=True,
    )

    # No request-id prefix: the id is carried by the log record/format
    # (RequestIDFilter), not embedded in the message text.
    assert "[Unauthorized] GET /v1/resource | token leaked" in message
    assert "token=***" in message
    assert "note='safe'" in message


@pytest.mark.parametrize(
    "key",
    ["refresh_token", "new_password", "client_secret", "X_API_KEY", "Authorization"],
)
def test_format_log_message_masks_a_secret_by_part_of_its_name(key: str) -> None:
    message = handlers.format_log_message(
        make_request(), "unauthorized", "refused", {key: "hunter2"}
    )

    assert f"{key}=***" in message
    assert "hunter2" not in message


def test_an_error_in_the_additional_info_is_scrubbed() -> None:
    message = handlers.format_log_message(
        make_request(),
        "error",
        "boom",
        {"cause": RedisError("SET secret@example.com"), "other": ValueError("kept")},
    )

    assert "cause=ScrubbedError('RedisError')" in message
    assert "other=ValueError('kept')" in message


def test_format_log_message_does_not_read_inbound_request_id_header() -> None:
    # A client-supplied X-Request-ID header must never be echoed into the
    # log message text; the id used comes from the contextvar via the
    # logging filter/format, not from request headers here.
    request = make_request(headers=[(b"x-request-id", b"req-123")])

    message = handlers.format_log_message(request, "error", "boom")

    assert "req-123" not in message


def test_format_log_message_truncates_long_text() -> None:
    request = make_request()
    long_message = "a" * 600

    message = handlers.format_log_message(request, "error", long_message)

    assert message.endswith("...")
    assert message.count("a") == 497


async def test_generic_handler_serializes_declared_status_and_code() -> None:
    response = await handle_core_exception(
        make_request(), exc.InstanceNotFoundException("User not found.")
    )
    assert response.status_code == 404
    assert json.loads(response.body) == {
        "code": "not_found",
        "message": "User not found.",
    }


async def test_generic_handler_defaults_message() -> None:
    response = await handle_core_exception(make_request(), exc.CoreException())
    assert json.loads(response.body) == {
        "code": "processing_error",
        "message": "No additional details available",
    }


async def test_generic_handler_emits_declared_headers_and_extras() -> None:
    response = await handle_core_exception(
        make_request(),
        exc.TooManyRequestsException("Too many requests", retry_after=30),
    )
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "30"
    assert json.loads(response.body) == {
        "code": "rate_limited",
        "message": "Too many requests",
        "retry_after": 30,
    }


async def test_generic_handler_captures_sentry_only_when_declared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[BaseException] = []
    monkeypatch.setattr(sentry_sdk, "capture_exception", captured.append)

    await handle_core_exception(make_request(), exc.InfrastructureException("boom"))
    assert len(captured) == 1

    await handle_core_exception(make_request(), exc.ServiceUnavailableException("down"))
    assert len(captured) == 1


async def test_an_infrastructure_failure_is_told_to_the_log_and_not_to_the_client(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    captured: list[BaseException] = []
    monkeypatch.setattr(sentry_sdk, "capture_exception", captured.append)
    try:
        raise exc.InfrastructureException("S3 is disabled: set S3_ENABLED=true")
    except exc.InfrastructureException as error:
        response = await handle_core_exception(make_request(), error)

    assert json.loads(response.body) == {
        "code": "infrastructure_error",
        "message": "Unexpected error",
    }
    [record] = caplog.records
    assert "set S3_ENABLED=true" in record.getMessage()
    assert "test_error_handlers.py" in caplog.text
    [reported] = captured
    assert isinstance(reported, exc.InfrastructureException)
    assert reported.message == "S3 is disabled: set S3_ENABLED=true"


async def test_a_refusal_is_logged_without_a_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG):
        await handle_core_exception(
            make_request(), exc.InstanceNotFoundException("User not found.")
        )

    [record] = caplog.records
    assert not record.exc_info


@pytest.mark.parametrize(("status_code", "printed"), [(500, True), (503, False)])
async def test_a_5xx_sentry_never_hears_of_is_logged_with_its_traceback(
    status_code: int, printed: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """The log is then the only place that tells where it happened. A 503 is left
    out: a probe answers one per poll."""

    class Unreported(exc.CoreException):
        pass

    error = Unreported("boom")
    error.status_code = status_code  # type: ignore[misc]
    with caplog.at_level(logging.INFO):
        await handle_core_exception(make_request(), error)

    [record] = caplog.records
    assert bool(record.exc_info) is printed


async def test_a_framework_5xx_is_logged_with_its_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    try:
        raise HTTPException(status_code=502, detail="Bad Gateway")
    except HTTPException as error:
        await handlers.handle_http_exception(make_request(), error)

    assert "test_error_handlers.py" in caplog.text


async def test_a_framework_5xx_logs_no_text_of_its_cause(
    _patch_response_logger: logging.Logger, caplog: pytest.LogCaptureFixture
) -> None:
    # Past root: the filter of its handler edits the record for everyone after it.
    _patch_response_logger.propagate = False
    _patch_response_logger.addHandler(caplog.handler)
    error = HTTPException(status_code=502, detail="Bad Gateway")
    # Joined here: the traceback prints the source lines of this file.
    secret = "@".join(("somebody", "example.com"))
    error.__cause__ = RedisError(f"unknown command 'SET {secret}'")

    await handlers.handle_http_exception(make_request(), error)

    assert "(from RedisError)" in caplog.text
    assert secret not in caplog.text


def test_the_logged_path_is_read_from_the_scope() -> None:
    """`request.url` raises on a query that is not UTF-8, and a WebSocket has no
    method; an error handler that fails turns a 422 into a 500."""
    http = Request({**make_request().scope, "path": "/x\ny", "query_string": b"\xff"})
    websocket = Request.__new__(Request)
    websocket.scope = {"type": "websocket", "path": "/ws"}

    lines = [
        handlers.format_log_message(request, "error", "boom", include_request_path=True)
        for request in (http, websocket)
    ]

    assert lines == ["[Error] GET /x%0Ay | boom", "[Error] WEBSOCKET /ws | boom"]


async def test_an_unknown_path_with_a_mangled_query_is_still_a_404(
    caplog: pytest.LogCaptureFixture,
) -> None:
    app = FastAPI()
    include_exceptions_handlers(app)
    # An HTTP client refuses to send such a query.
    scope = {
        **make_request().scope,
        "path": "/no\x1b\x0bpe",
        "query_string": b"\xff",
    }
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    with caplog.at_level(logging.DEBUG):
        await app(scope, receive, send)

    assert sent[0]["status"] == 404
    assert "GET /no%1B%0Bpe | Not Found" in caplog.text


async def test_generic_handler_reports_no_text_of_a_driver_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[BaseException] = []
    monkeypatch.setattr(sentry_sdk, "capture_exception", captured.append)
    error = exc.InfrastructureException("Broker is unavailable")
    error.__cause__ = RedisError("unknown command 'SET secret@example.com'")

    await handle_core_exception(make_request(), error)

    [reported] = captured
    assert str(reported) == (
        "InfrastructureException: Broker is unavailable (from RedisError)"
    )
    assert reported.__cause__ is None


async def test_request_validation_handler_shapes_errors_list() -> None:
    validation_error = make_request_validation_error()
    response = await handle_request_validation_exception(
        make_request(), validation_error
    )
    body = json.loads(response.body)
    assert response.status_code == 422
    assert body["code"] == "validation_error"
    assert body["message"] == "Request validation failed"
    assert all(set(item) == {"field", "message"} for item in body["errors"])


def test_format_validation_errors_keeps_non_leading_body_segment() -> None:
    # Only the leading "body" prefix FastAPI adds is dropped; a field that is
    # itself literally named "body" further down the path must survive.
    errors = [
        {
            "loc": ("body", "payload", "body"),
            "msg": "field required",
            "type": "missing",
        }
    ]

    formatted = handlers._format_validation_errors(errors)

    assert formatted == [{"field": "payload.body", "message": "field required"}]


async def test_backend_validation_handler_hides_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: list[BaseException] = []
    monkeypatch.setattr(sentry_sdk, "capture_exception", captured.append)
    response = await handle_validation_error(make_request(), make_pydantic_error())
    assert response.status_code == 500
    assert json.loads(response.body) == {
        "code": "internal_error",
        "message": "Unexpected error",
    }
    assert len(captured) == 1


def test_format_error_response_defaults_message_when_blank() -> None:
    body = handlers.format_error_response(ErrorCode.NOT_FOUND, None)
    assert body == {
        "code": ErrorCode.NOT_FOUND,
        "message": "No additional details available",
    }


def _all_core_exception_classes() -> list[type[exc.CoreException]]:
    found: list[type[exc.CoreException]] = []
    stack: list[type[exc.CoreException]] = [exc.CoreException]
    while stack:
        current = stack.pop()
        found.append(current)
        stack.extend(current.__subclasses__())
    return found


ALLOWED_EXTRA_KEYS = {"retry_after", "errors"}
# Constructor arguments an exception requires beyond the message.
REQUIRED_ARGUMENTS: dict[type[exc.CoreException], dict[str, str]] = {
    RefreshTokenReuseError: {"subject_id": "subject", "session_id": "session"},
}


@pytest.mark.parametrize("exception_class", _all_core_exception_classes())
async def test_every_exception_answers_the_error_contract(
    exception_class: type[exc.CoreException],
) -> None:
    error = exception_class("boom", **REQUIRED_ARGUMENTS.get(exception_class, {}))
    response = await handle_core_exception(make_request(), error)
    body = json.loads(response.body)
    assert set(body) - ALLOWED_EXTRA_KEYS == {"code", "message"}
    assert body["code"] in set(ErrorCode)
    assert response.status_code == exception_class.status_code


async def test_http_exception_handler_translates_401_and_passes_headers() -> None:
    # FastAPI's Security utilities raise a bare HTTPException when credentials
    # are missing; this is the smoke-tested regression for GET /v1/users/me.
    unauthenticated = HTTPException(
        status_code=401,
        detail="Not authenticated",
        headers={"WWW-Authenticate": 'Basic realm="docs"'},
    )
    response = await handlers.handle_http_exception(make_request(), unauthenticated)
    assert response.status_code == 401
    assert json.loads(response.body) == {
        "code": "unauthorized",
        "message": "Not authenticated",
    }
    assert response.headers["WWW-Authenticate"] == 'Basic realm="docs"'


async def test_http_exception_handler_translates_404() -> None:
    # Starlette's router raises this for an unmatched path.
    not_found = HTTPException(status_code=404, detail="Not Found")
    response = await handlers.handle_http_exception(make_request(), not_found)
    assert response.status_code == 404
    assert json.loads(response.body) == {"code": "not_found", "message": "Not Found"}


async def test_http_exception_handler_translates_405() -> None:
    wrong_method = HTTPException(status_code=405, detail="Method Not Allowed")
    response = await handlers.handle_http_exception(make_request(), wrong_method)
    assert response.status_code == 405
    assert json.loads(response.body)["code"] == "method_not_allowed"


async def test_http_exception_handler_maps_unknown_status_to_processing_error() -> None:
    teapot = HTTPException(status_code=418, detail="I'm a teapot")
    response = await handlers.handle_http_exception(make_request(), teapot)
    assert json.loads(response.body)["code"] == "processing_error"


async def test_http_exception_handler_maps_5xx_to_internal_error() -> None:
    bad_gateway = HTTPException(status_code=502, detail="Bad Gateway")
    response = await handlers.handle_http_exception(make_request(), bad_gateway)
    assert json.loads(response.body)["code"] == "internal_error"


async def test_http_exception_handler_omits_body_for_bodyless_status() -> None:
    # 304 (and 204/1xx) must not carry a body; a JSON error payload there
    # would be a protocol violation.
    not_modified = HTTPException(status_code=304)
    response = await handlers.handle_http_exception(make_request(), not_modified)
    assert response.status_code == 304
    assert response.body == b""


async def test_backend_validation_error_keeps_the_input_out_of_logs_and_sentry(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A response model failing on a user's row must not ship that row's
    values: `str(exc)` and `errors()` both carry `input`."""
    captured: list[BaseException] = []
    monkeypatch.setattr(sentry_sdk, "capture_exception", captured.append)
    # Joined here: the traceback prints this source line.
    secret = "@".join(("secret", "example.com"))
    try:
        SampleModel.model_validate({"field": secret})
    except ValidationError as error:
        validation_error = error

    with caplog.at_level(logging.DEBUG, logger="response_logger_test"):
        await handle_validation_error(make_request(), validation_error)

    assert "secret@example.com" not in caplog.text
    assert "SampleModel: field: int_parsing" in caplog.text
    assert "test_error_handlers.py" in caplog.text
    [reported] = captured
    assert "secret@example.com" not in str(reported)
    assert reported.__cause__ is None


async def test_request_validation_handler_leaves_the_input_out() -> None:
    """The input can be the whole body, a password in it included, and must be
    neither copied nor answered."""

    class Uncopyable(list[str]):
        def __iter__(self) -> Iterator[str]:
            raise AssertionError("the input was walked")

    error = {"loc": ("body", "password"), "msg": "Invalid", "type": "string_type"}
    response = await handle_request_validation_exception(
        make_request(),
        RequestValidationError([{**error, "input": Uncopyable(["s3cret"])}]),
    )

    assert json.loads(response.body)["errors"] == [
        {"field": "password", "message": "Invalid"}
    ]


async def test_request_validation_handler_answers_a_bounded_number_of_errors() -> None:
    errors = [
        {"loc": ("body", f"key{number}"), "msg": "Extra", "type": "extra_forbidden"}
        for number in range(handlers.MAX_ANSWERED_ERRORS + 1)
    ]

    response = await handle_request_validation_exception(
        make_request(), RequestValidationError(errors)
    )

    fields = [error["field"] for error in json.loads(response.body)["errors"]]
    assert fields == [f"key{n}" for n in range(handlers.MAX_ANSWERED_ERRORS)]
