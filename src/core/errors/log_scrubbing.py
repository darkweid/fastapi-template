from collections.abc import Iterator
import logging
import re

from src.core.errors.describe import describe_error, printed, reportable

_SHORTEST_DISTINCT_TEXT = 4


def _arguments(record: logging.LogRecord) -> Iterator[object]:
    if isinstance(record.args, dict):
        yield from record.args.values()
    elif record.args:
        yield from record.args


def logged_stand_in(record: logging.LogRecord) -> BaseException | None:
    """The stand-in of the first echoing error the record was logged with: the
    traceback, an argument or an `extra`. An error whose text a library put into the
    message itself is not recognized."""
    raised = record.exc_info[1] if record.exc_info else None
    for item in (raised, *_arguments(record), *vars(record).values()):
        if isinstance(item, BaseException):
            stand_in = reportable(item)
            if stand_in is not item:
                return stand_in
    return None


def _scrubbed_argument(argument: object) -> object:
    if isinstance(argument, BaseException):
        return reportable(argument)
    # taskiq logs a message it cannot parse as raw bytes, task arguments
    # included.
    if isinstance(argument, (bytes, bytearray, memoryview)):
        return f"<{len(argument)} bytes>"
    return argument


def _take_out_of_the_message(record: logging.LogRecord, error: BaseException) -> None:
    """asyncio prints the task that failed, and its repr holds the repr of the error."""
    if not isinstance(record.msg, str):
        return
    patterns = []
    for text in filter(None, (printed(error, repr), printed(error))):
        pattern = re.escape(text)
        # Inside other words a text this short is chance, on its own it may be a
        # code.
        if len(text) < _SHORTEST_DISTINCT_TEXT:
            pattern = rf"(?<!\w){pattern}(?!\w)"
        patterns.append(pattern)
    if patterns:
        description = describe_error(error)
        record.msg = re.sub("|".join(patterns), lambda _: description, record.msg)


class ScrubbedTracebacks(logging.Filter):
    """Keep user data out of the errors and raw bytes a library logs itself.

    Done in the log record: whatever handles the exception later still sees the
    original.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and record.exc_info[1] is not None:
            raised = record.exc_info[1]
            error = reportable(raised)
            if error is not raised:
                _take_out_of_the_message(record, raised)
            record.exc_info = (type(error), error, error.__traceback__)
        if isinstance(record.args, dict):
            record.args = {
                key: _scrubbed_argument(value) for key, value in record.args.items()
            }
        elif record.args:
            record.args = tuple(_scrubbed_argument(item) for item in record.args)
        return True


class WebSocketQueries(logging.Filter):
    """Cut the query off the path uvicorn logs for each WebSocket: a browser cannot set
    a header there, so clients put their token in the query."""

    def filter(self, record: logging.LogRecord) -> bool:
        if '"WebSocket %s"' in str(record.msg) and isinstance(record.args, tuple):
            client, path, *rest = record.args
            record.args = (client, str(path).partition("?")[0], *rest)
        return True


def install_log_scrubbing(logger_name: str) -> None:
    """The exact logger the records are created on: a logger's filters do not see the
    records of its children."""
    logging.getLogger(logger_name).addFilter(ScrubbedTracebacks())
