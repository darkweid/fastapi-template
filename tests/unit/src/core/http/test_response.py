import json
import pickle

from multidict import CIMultiDict, CIMultiDictProxy
import pytest
from starlette.requests import Request

from src.core.errors import handlers
from src.core.errors.describe import describe_error
from src.core.http.errors import HttpTransportError
from src.core.http.response import HttpResponse
from src.core.http.status import is_permanent_failure
from tests.helpers.logs import capture_logger


def _response(
    status: int, body: bytes, headers: dict[str, str] | None = None
) -> HttpResponse:
    return HttpResponse(
        status=status, headers=CIMultiDictProxy(CIMultiDict(headers or {})), body=body
    )


def test_json_reads_the_body() -> None:
    assert _response(200, b'{"a": 1}').json() == {"a": 1}


def test_an_unreadable_body_is_none_for_the_lenient_reader() -> None:
    """A proxy's HTML error page must not hide the status that came with it."""
    response = _response(502, b"<html>bad gateway</html>")

    assert response.json_or_none() is None
    with pytest.raises(ValueError):
        response.json()


def test_invalid_utf8_is_none_too() -> None:
    assert _response(200, b"\xff\xfe\xfa").json_or_none() is None


@pytest.mark.parametrize(
    ("status", "ok"), [(199, False), (200, True), (299, True), (300, False)]
)
def test_ok_means_2xx(status: int, ok: bool) -> None:
    assert _response(status, b"").ok is ok


@pytest.mark.parametrize(
    ("status", "permanent"),
    [
        (400, True),
        (401, True),
        (404, True),
        (408, False),
        (429, False),
        (500, False),
        (200, False),
    ],
)
def test_only_a_4xx_other_than_timeout_or_rate_limit_is_permanent(
    status: int, permanent: bool
) -> None:
    assert is_permanent_failure(status) is permanent


def test_a_transport_error_names_the_operation_and_the_class_only() -> None:
    error = HttpTransportError(
        "telegram.send", "ClientConnectorError", request_sent=False, transient=True
    )

    assert str(error) == "telegram.send: ClientConnectorError"
    assert (error.request_sent, error.transient) == (False, True)


async def test_a_failed_provider_call_answers_a_fixed_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The operation and the failure are for the log, not for whoever called us."""
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    error = HttpTransportError("telegram.send", "ClientConnectorError")

    with capture_logger(caplog, handlers.response_logger):
        response = await handlers.handle_core_exception(request, error)

    assert json.loads(response.body) == {
        "code": "infrastructure_error",
        "message": "An external service request failed.",
    }
    assert "telegram.send" in caplog.text
    assert "ClientConnectorError" in caplog.text
    assert describe_error(error) == (
        "HttpTransportError: telegram.send: ClientConnectorError"
    )


def test_a_transport_error_survives_a_copy() -> None:
    error = HttpTransportError("telegram.send", "Boom", request_sent=False)

    copied = pickle.loads(pickle.dumps(error))

    assert (str(copied), copied.request_sent) == ("telegram.send: Boom", False)


def test_a_transport_error_without_a_classification_is_never_repeated() -> None:
    """A retry policy reads these flags; an unclassified failure must not
    send a request twice."""
    error = HttpTransportError("telegram.send")

    assert (error.request_sent, error.transient) == (True, False)


def test_a_deeply_nested_body_is_none_for_the_lenient_reader() -> None:
    """A hostile proxy page must not crash the reader meant to survive it."""
    assert _response(502, b"[" * 100_000).json_or_none() is None


def test_text_decodes_with_the_declared_charset() -> None:
    response = _response(
        200,
        "Привет".encode("cp1251"),
        {"Content-Type": "text/plain; charset=windows-1251"},
    )

    assert response.text() == "Привет"


@pytest.mark.parametrize(
    "content_type", [None, "text/plain", "text/plain; charset=no-such-charset"]
)
def test_text_falls_back_to_utf8(content_type: str | None) -> None:
    headers = {"Content-Type": content_type} if content_type else None

    assert _response(200, "ok ü".encode(), headers).text() == "ok ü"
