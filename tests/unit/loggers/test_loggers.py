from collections.abc import Iterator
from contextlib import contextmanager
import json
import logging
import sys

import pytest

import loggers
from src.core.request_context import request_id_var


@pytest.fixture(autouse=True)
def _reset_json_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    # LOG_JSON is read once at import time into a module-level flag; tests
    # that flip it monkeypatch the flag directly rather than re-importing.
    monkeypatch.setattr(loggers, "LOG_JSON", False)


def _make_test_logger(name: str, *, plain_format: bool = False) -> logging.Logger:
    logger = logging.getLogger(name)
    logger.handlers = []
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(
        loggers._build_stream_handler(
            loggers._PLAIN_FORMAT if plain_format else loggers._LOG_FORMAT
        )
    )
    return logger


def _last_record_via_capture(logger: logging.Logger) -> logging.LogRecord:
    captured: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    handler = _Capture()
    logger.addHandler(handler)
    try:
        logger.info("hello")
    finally:
        logger.removeHandler(handler)
    return captured[-1]


def test_request_id_filter_defaults_to_dash_outside_request_context() -> None:
    logger = _make_test_logger("test.logger.no_context")
    record = _last_record_via_capture(logger)
    assert record.request_id == "-"


def test_request_id_filter_reads_contextvar_when_set() -> None:
    logger = _make_test_logger("test.logger.with_context")
    token = request_id_var.set("abc-123")
    try:
        record = _last_record_via_capture(logger)
    finally:
        request_id_var.reset(token)
    assert record.request_id == "abc-123"


def test_get_logger_attaches_request_id_filter_to_its_handler() -> None:
    logger = loggers.get_logger("test.logger.get_logger_filter")
    handler = logger.handlers[0]
    assert any(isinstance(f, loggers.RequestIDFilter) for f in handler.filters)


def test_worker_style_logger_unaffected_by_missing_request_context() -> None:
    # taskiq_worker imports loggers too; records logged outside any request
    # (e.g. from a task) must not error and must fall back to "-".
    logger = _make_test_logger("test.logger.worker_style", plain_format=True)
    assert request_id_var.get() is None
    record = _last_record_via_capture(logger)
    assert record.request_id == "-"


def test_json_formatter_round_trips_exact_field_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loggers, "LOG_JSON", True)
    logger = _make_test_logger("test.logger.json")
    token = request_id_var.set("json-req-id")
    try:
        record = _last_record_via_capture(logger)
    finally:
        request_id_var.reset(token)

    formatter = loggers.JsonLogFormatter()
    formatted = formatter.format(record)
    payload = json.loads(formatted)

    assert set(payload) == {
        "timestamp",
        "level",
        "logger",
        "message",
        "request_id",
        "process",
    }
    assert payload["level"] == "INFO"
    assert payload["logger"] == "test.logger.json"
    assert payload["message"] == "hello"
    assert payload["request_id"] == "json-req-id"
    assert isinstance(payload["process"], int)


def test_json_formatter_includes_exc_info_when_present() -> None:
    formatter = loggers.JsonLogFormatter()
    logger = logging.getLogger("test.logger.json_exc")
    try:
        raise ValueError("boom")
    except ValueError:
        record = logger.makeRecord(
            logger.name,
            logging.ERROR,
            __file__,
            0,
            "failure",
            (),
            exc_info=sys.exc_info(),
        )
    record.request_id = "-"
    formatted = formatter.format(record)
    payload = json.loads(formatted)

    assert "exc_info" in payload
    assert "ValueError: boom" in payload["exc_info"]


def test_json_formatter_omits_exc_info_when_absent() -> None:
    formatter = loggers.JsonLogFormatter()
    logger = logging.getLogger("test.logger.json_no_exc")
    record = logger.makeRecord(
        logger.name, logging.INFO, __file__, 0, "fine", (), exc_info=None
    )
    record.request_id = "-"
    formatted = formatter.format(record)
    payload = json.loads(formatted)

    assert "exc_info" not in payload


def test_get_logger_uses_json_formatter_when_log_json_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loggers, "LOG_JSON", True)
    handler = loggers._build_stream_handler(loggers._LOG_FORMAT)
    assert isinstance(handler.formatter, loggers.JsonLogFormatter)


def test_get_logger_uses_text_formatter_when_log_json_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(loggers, "LOG_JSON", False)
    handler = loggers._build_stream_handler(loggers._LOG_FORMAT)
    assert isinstance(handler.formatter, logging.Formatter)
    assert not isinstance(handler.formatter, loggers.JsonLogFormatter)


def test_configure_unconfigured_root_leaves_a_configured_root_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The scheduler and a spawn worker configure root through the taskiq CLI
    (unless run with --no-configure-logging) before importing the app; a second
    handler would print every line twice."""
    root = logging.getLogger()
    existing = logging.NullHandler()
    monkeypatch.setattr(root, "handlers", [existing])
    monkeypatch.setattr(root, "level", logging.WARNING)

    loggers.configure_unconfigured_root()

    assert root.handlers == [existing]
    assert root.level == logging.WARNING


def test_an_error_goes_to_stderr_and_the_rest_to_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """journald reads the severity of a container's line from its stream."""
    logger = _make_test_logger("test.logger.streams")

    logger.warning("degraded")
    logger.error("broken")
    logger.info("fine")

    captured = capsys.readouterr()
    assert [line.split(": ")[-1] for line in captured.out.splitlines()] == [
        "degraded",
        "fine",
    ]
    assert [line.split(": ")[-1] for line in captured.err.splitlines()] == ["broken"]


@pytest.mark.parametrize(
    ("text", "printed"),
    [
        ("a\n2026-01-01 [INFO]| forged", "a\\n2026-01-01 [INFO]| forged"),
        ("a\r\x1b[2Jb\x7f\x9b", "a\\r\\x1b[2Jb\\x7f\\x9b"),
        ("a\u2028b\u2029", "a\\u2028b\\u2029"),
        ("a\ud800b", "a\\ud800b"),
        ("tab\there", "tab\\there"),
        ("a\u202eb\u2066c\u200f", "a\\u202eb\\u2066c\\u200f"),
        ("Привет, 世界", "Привет, 世界"),
        ("ends with a break\n", "ends with a break"),
    ],
)
def test_a_control_character_in_a_message_is_printed_escaped(
    text: str, printed: str, capsys: pytest.CaptureFixture[str]
) -> None:
    _make_test_logger("test.logger.control").info("%s", text)

    out = capsys.readouterr().out
    assert out.endswith(f": {printed}\n")
    assert out.count("\n") == 1


def test_a_traceback_keeps_its_lines_and_forges_none(
    capsys: pytest.CaptureFixture[str],
) -> None:
    logger = _make_test_logger("test.logger.traceback")
    try:
        raise ValueError("a\n2026-01-01 [INFO]| forged \x1b[2J\u202e")
    except ValueError:
        logger.exception("failed", stack_info=True)

    first, *rest = capsys.readouterr().err.splitlines()
    assert first.endswith(": failed")
    assert "  Traceback (most recent call last):" in rest
    assert "  2026-01-01 [INFO]| forged \\x1b[2J\\u202e" in rest
    assert "  Stack (most recent call last):" in rest
    assert all(line.startswith("  ") for line in rest)


def test_json_lines_go_to_the_same_streams_with_nothing_escaped_twice(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(loggers, "LOG_JSON", True)
    logger = _make_test_logger("test.logger.json_streams")

    logger.info("a\nb")
    logger.error("c\x1b")

    captured = capsys.readouterr()
    assert json.loads(captured.out)["message"] == "a\nb"
    assert json.loads(captured.err)["message"] == "c\x1b"


@contextmanager
def bare_logging() -> Iterator[logging.Logger]:
    """
    Root as a new process has it, and the servers' loggers as uvicorn sets them.

    Entered in the test's body: pytest gives root its own handlers after the
    fixtures are set up.
    """
    root = logging.getLogger()
    names = (
        "uvicorn",
        "uvicorn.error",
        "gunicorn.error",
        loggers._SQL_ECHO_LOGGER,
    )
    touched = [root, *map(logging.getLogger, names)]
    saved = [(item, item.handlers, item.level, item.propagate) for item in touched]
    root.handlers = []
    root.setLevel(logging.WARNING)
    for logger in touched[1:]:
        logger.handlers = [logging.StreamHandler(sys.stderr)]
        logger.propagate = logger.name == loggers._SQL_ECHO_LOGGER
        logger.setLevel(logging.INFO)
    try:
        yield root
    finally:
        for logger, handlers, level, propagate in saved:
            logger.handlers = handlers
            logger.propagate = propagate
            logger.setLevel(level)


def test_every_library_line_of_the_api_is_printed_once_in_one_format(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Written out: a name missing from the module's own list must fail here.
    servers = ["uvicorn", "uvicorn.error", "gunicorn.error"]
    names = [*servers, loggers._SQL_ECHO_LOGGER, "asyncio", "library"]

    with bare_logging():
        loggers.configure_server_logging()
        for name in names:
            logging.getLogger(name).info("from %s", name)

    captured = capsys.readouterr()
    assert captured.err == ""
    lines = captured.out.splitlines()
    assert [line.split("| ", 1)[1] for line in lines] == [
        f"{name}: from {name}" for name in names
    ]


@pytest.mark.parametrize("name", ["httpx", "httpx2"])
def test_the_url_of_a_request_httpx_makes_is_not_logged(
    name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """At INFO they print every URL whole, and an API may take its token there."""
    # The import of the application may have set it already.
    logging.getLogger(name).setLevel(logging.NOTSET)
    with bare_logging():
        loggers.configure_unconfigured_root()
        logging.getLogger(name).info("HTTP Request: GET https://api.invalid/?token=a")
        logging.getLogger(name).warning("kept")

    out = capsys.readouterr().out
    assert "token" not in out
    assert "kept" in out


def test_a_configured_root_keeps_the_servers_loggers_too() -> None:
    """A fork that starts the server with `--log-config` decides for itself."""
    with bare_logging() as root:
        root.handlers = [logging.NullHandler()]
        servers = [logging.getLogger(name) for name in loggers._SERVER_LOGGERS]
        before = [logger.handlers for logger in servers]

        loggers.configure_server_logging()

        assert [logger.handlers for logger in servers] == before
        assert all(before)


def test_root_never_logs_at_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    """Libraries print message bodies, headers and task arguments there."""
    monkeypatch.setattr(loggers, "log_level", logging.DEBUG)

    with bare_logging() as root:
        loggers.configure_server_logging()

        assert root.level == logging.INFO
