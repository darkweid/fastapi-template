import asyncio
import gc
import io
import logging

import pytest
from redis.exceptions import ResponseError
from sqlalchemy.exc import DBAPIError
from uvicorn.protocols.utils import get_path_with_query_string

from loggers import TextLogFormatter
from src.core.errors.describe import reportable
from src.core.errors.exceptions import CoreException
from src.core.errors.log_scrubbing import ScrubbedTracebacks, WebSocketQueries


@pytest.fixture
def asyncio_log(monkeypatch: pytest.MonkeyPatch) -> io.StringIO:
    """What the handler of root prints of asyncio's own records."""
    text = io.StringIO()
    handler = logging.StreamHandler(text)
    handler.setFormatter(TextLogFormatter("%(name)s: %(message)s"))
    handler.addFilter(ScrubbedTracebacks())
    logger = logging.getLogger("asyncio")
    monkeypatch.setattr(logger, "handlers", [handler])
    monkeypatch.setattr(logger, "propagate", False)
    return text


@pytest.mark.parametrize("grouped", [False, True])
async def test_a_forgotten_task_leaves_no_input_in_the_log(
    asyncio_log: io.StringIO, grouped: bool
) -> None:
    """asyncio puts the repr of the task, its error included, into the message."""
    # Joined here: the traceback prints the source lines of this file.
    secret = "@".join(("somebody", "example.com"))

    async def forgotten() -> None:
        error = DBAPIError("SELECT 1", None, ValueError(secret))
        raise ExceptionGroup(secret, [error]) if grouped else error

    task = asyncio.create_task(forgotten())
    await asyncio.wait([task])
    del task
    gc.collect()

    printed = asyncio_log.getvalue()
    assert "Task exception was never retrieved" in printed
    assert "in forgotten" in printed
    assert "DBAPIError driver=ValueError" in printed
    assert secret not in printed


async def test_a_forgotten_task_with_an_ordinary_error_is_printed_whole(
    asyncio_log: io.StringIO,
) -> None:
    async def forgotten() -> None:
        raise RuntimeError("plain text of our own")

    task = asyncio.create_task(forgotten())
    await asyncio.wait([task])
    del task
    gc.collect()

    assert "exception=RuntimeError('plain text of our own')" in asyncio_log.getvalue()


def logged(message: str, error: BaseException) -> str:
    """The message the filter leaves of a record logged with `error`."""
    record = logging.LogRecord(
        "library", logging.ERROR, "", 1, message, None, (type(error), error, None)
    )
    ScrubbedTracebacks().filter(record)
    return record.getMessage()


def test_the_text_of_the_error_leaves_the_message_too() -> None:
    error = DBAPIError("SELECT 1", None, ValueError("somebody@example.com"))

    assert logged(f"job failed: {error}!", error) == (
        "job failed: DBAPIError driver=ValueError!"
    )


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("a task has failed: a", "ResponseError task has failed: ResponseError"),
        (f"repr is {ResponseError('a')!r}", "repr is ResponseError"),
    ],
)
def test_a_short_text_is_taken_out_as_a_word_only(message: str, expected: str) -> None:
    """Inside other words it is chance, and replacing it garbles the line."""
    assert logged(message, ResponseError("a")) == expected


@pytest.mark.parametrize("secret", ["123", "4821"])
def test_a_short_secret_is_taken_out_of_the_message(secret: str) -> None:
    assert secret not in logged(f"code={secret}, refused", ResponseError(secret))


class Unprintable(DBAPIError):
    def __str__(self) -> str:
        raise RuntimeError("no text")

    __repr__ = __str__


class UnprintableOfOurs(CoreException):
    def __str__(self) -> str:
        raise RuntimeError("no text")


def test_an_error_that_cannot_be_printed_does_not_break_its_logging() -> None:
    """The filter runs inside the call that logs, so what it raises lands there."""
    error = Unprintable("SELECT 1", None, ValueError("x"))
    ours = UnprintableOfOurs("message")
    ours.__cause__ = ResponseError("x")

    assert logged("job failed", error) == "job failed"
    assert logged("job failed", ours) == "job failed"
    assert str(reportable(ours)) == "UnprintableOfOurs (from ResponseError)"


@pytest.mark.parametrize(
    ("message", "status", "printed"),
    [
        ('%s - "WebSocket %s" [accepted]', (), 'peer - "WebSocket /ws/a" [accepted]'),
        ('%s - "WebSocket %s" 403', (), 'peer - "WebSocket /ws/a" 403'),
        ('%s - "WebSocket %s" %d', (503,), 'peer - "WebSocket /ws/a" 503'),
    ],
)
def test_the_query_of_a_websocket_is_not_logged(
    message: str, status: tuple[int, ...], printed: str
) -> None:
    path = get_path_with_query_string(
        {"path": "/ws/a", "query_string": b"token=abc?token=def"}  # type: ignore[typeddict-item]
    )
    args = ("peer", path, *status)
    record = logging.LogRecord(
        "uvicorn.error", logging.INFO, "", 1, message, args, None
    )

    WebSocketQueries().filter(record)

    assert record.getMessage() == printed


def test_other_lines_of_the_server_are_left_alone() -> None:
    args = ("a?b", "c?d")
    record = logging.LogRecord(
        "uvicorn.error", logging.INFO, "", 1, "%s %s", args, None
    )

    WebSocketQueries().filter(record)

    assert record.getMessage() == "a?b c?d"
