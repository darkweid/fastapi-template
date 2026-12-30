from datetime import datetime, timezone
import json
import logging
import os
import re
import sys
from typing import Any

from src.core.request_context import get_request_id

_LOG_FORMAT = (
    "%(asctime)s [%(levelname)s]|[%(process)d]|[%(request_id)s]| %(name)s: %(message)s"
)
_PLAIN_FORMAT = "%(asctime)s [%(process)d]|[%(request_id)s]| %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

log_level = getattr(logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO)

# Structured JSON logs for log aggregators that parse container output (e.g. a
# platform shipping to a log index); text formats stay the default
# for local/dev readability. Parsed with the same tolerant boolean spelling
# as LOG_LEVEL's siblings elsewhere in the app.
LOG_JSON = os.environ.get("LOG_JSON", "false").strip().lower() in {
    "1",
    "true",
    "t",
    "yes",
    "y",
    "on",
}


# The servers' own loggers. Each has handlers and a format of its own by the time
# the application is imported.
_SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "gunicorn.error")
# SQLAlchemy gives this one a handler of its own when DB_ECHO is on.
_SQL_ECHO_LOGGER = "sqlalchemy.engine.Engine"
# At INFO they print the whole URL of every request, and it may hold a token.
_URL_LOGGERS = ("httpx", "httpx2")

# DEL, C1, the two Unicode line breaks, the marks that reorder the text around them,
# and lone surrogates, which a UTF-8 stream refuses.
_UNSAFE = (
    r"\x7f-\x9f\u2028\u2029\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069\ud800-\udfff"
)
# With all of C0, or all but the tab and the line break.
_CONTROL = re.compile(rf"[\x00-\x1f{_UNSAFE}]")
_CONTROL_IN_TRACEBACK = re.compile(rf"[\x00-\x08\x0b-\x1f{_UNSAFE}]")


def _escaped(match: re.Match[str]) -> str:
    return match[0].encode("unicode_escape").decode()


class TextLogFormatter(logging.Formatter):
    """
    One line per record, whatever text got into it: a line break or a terminal
    sequence a client sent is printed escaped.

    A traceback keeps its lines, indented, so that a line break inside an error's
    message cannot start what looks like a record.
    """

    def formatMessage(self, record: logging.LogRecord) -> str:
        return _CONTROL.sub(_escaped, super().formatMessage(record).rstrip("\n"))

    def formatException(self, ei: Any) -> str:
        return self._indented(super().formatException(ei))

    def formatStack(self, stack_info: str) -> str:
        return self._indented(super().formatStack(stack_info))

    @staticmethod
    def _indented(text: str) -> str:
        escaped = _CONTROL_IN_TRACEBACK.sub(_escaped, text)
        return "\n".join(f"  {line}" for line in escaped.split("\n"))


class SplitStreamHandler(logging.StreamHandler):  # type: ignore[type-arg]
    """
    ERROR and above to stderr, the rest to stdout: journald and `docker logs` tell
    the severity of a line by its stream alone.
    """

    def emit(self, record: logging.LogRecord) -> None:
        # Safe to switch: `handle` holds the handler's lock around `emit`.
        self.stream = sys.stderr if record.levelno >= logging.ERROR else sys.stdout
        super().emit(record)


class RequestIDFilter(logging.Filter):
    """Stamps every record with the id of the request or worker task being handled.

    Outside both (startup/shutdown code) there is no contextvar value, so
    records fall back to "-" rather than being missing the field entirely -
    formats reference %(request_id)s unconditionally.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.request_id = get_request_id() or "-"
        return True


class JsonLogFormatter(logging.Formatter):
    """Renders one JSON object per line instead of the text formats."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(
                record.created, tz=timezone.utc
            ).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
            "process": record.process,
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def _build_formatter(fmt: str) -> logging.Formatter:
    if LOG_JSON:
        return JsonLogFormatter()
    return TextLogFormatter(fmt, _DATE_FORMAT)


def _build_stream_handler(fmt: str) -> SplitStreamHandler:
    handler = SplitStreamHandler()
    handler.setLevel(log_level)
    handler.setFormatter(_build_formatter(fmt))
    handler.addFilter(RequestIDFilter())
    return handler


def get_logger(name: str, *, plain_format: bool = False) -> logging.Logger:
    """Writes to the standard streams only. Containers own log shipping; files and
    rotation are deliberately not this process's job."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger
    logger.setLevel(log_level)
    logger.addHandler(
        _build_stream_handler(_PLAIN_FORMAT if plain_format else _LOG_FORMAT)
    )
    logger.propagate = False
    return logger


def configure_unconfigured_root(*filters: logging.Filter) -> bool:
    """Gives the root logger the project handler in a process that started with
    none, such as the API or a taskiq worker process under forkserver. False when
    it had one: a second would print every line twice.

    `filters` see the records of every library. They are passed in and not
    imported, because the worker's healthcheck imports this package and must not
    load what the scrubbing needs.

    The level never drops below INFO whatever LOG_LEVEL says: taskiq logs every
    message it receives, task arguments included, at DEBUG.
    """
    root = logging.getLogger()
    if root.handlers:
        return False
    root.setLevel(max(log_level, logging.INFO))
    handler = _build_stream_handler(_LOG_FORMAT)
    for item in filters:
        handler.addFilter(item)
    root.addHandler(handler)
    # SQLAlchemy adds its own to a logger that has none.
    logging.getLogger(_SQL_ECHO_LOGGER).handlers = [logging.NullHandler()]
    for name in _URL_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    return True


def configure_server_logging(*filters: logging.Filter) -> None:
    """
    One format, one request id and one scrubbing for every line of an API process:
    the libraries' and asyncio's through root, uvicorn's and gunicorn's as well.

    Leaves everything alone where someone configured root, `--log-config` included.
    """
    if not configure_unconfigured_root(*filters):
        return
    for name in _SERVER_LOGGERS:
        logger = logging.getLogger(name)
        # A new list: the gunicorn worker class shares one between two loggers.
        logger.handlers = []
        logger.propagate = True
