from collections.abc import Callable, Sequence
import logging
from typing import TYPE_CHECKING, Any

import sentry_sdk
from sentry_sdk.integrations import Integration
from sentry_sdk.integrations.aiohttp import AioHttpIntegration
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration
from sentry_sdk.types import Breadcrumb, BreadcrumbHint, Event, Hint, SpanJSON

from loggers import get_logger
from src.core.errors.describe import reportable
from src.core.errors.log_scrubbing import logged_stand_in
from src.core.request_context import get_request_id
from src.main.config import config

if TYPE_CHECKING:
    from sentry_sdk._types import DataCollectionUserOptions

logger = get_logger(__name__)

_sentry_initialized = False


BeforeSend = Callable[[Event, Hint], Event | None]
BeforeSendSpan = Callable[[SpanJSON, Hint], SpanJSON | None]

# The SDK collects user info, frame locals, HTTP bodies, cookies, query
# values, headers and task arguments by default. Locals, bodies and query
# values carry phone numbers, OTP codes and passwords, cookies the refresh
# token, task arguments email addresses, proxy headers the client IP, and the
# scrubber matches key names only. An unknown key here is ignored silently.
DATA_COLLECTION: DataCollectionUserOptions = {
    "user_info": False,
    "stack_frame_variables": False,
    "http_bodies": [],
    "cookies": {"mode": "off"},
    "url_query_params": {"mode": "off"},
    # Added to the SDK's own denylist, which already drops Authorization.
    "http_headers": {
        "request": {
            "mode": "denylist",
            "terms": ["forwarded", "real-ip", "client-ip", "connecting-ip"],
        }
    },
    "database_query_data": False,
    "queues": False,
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "graphql": {"document": False, "variables": False},
}


def _scrub_event(event: Event, hint: Hint) -> None:
    """
    Take the text of an error that echoes input out of an event made from it.

    Sentry captures an exception on its own where no handler of ours runs, such
    as one raised after the response started. The exception is renamed in place
    and not rebuilt from the stand-in: by now the event is serialized and its
    frames are marked in_app, which the SDK would not do again.
    """
    exc_info = hint.get("exc_info")
    error = exc_info[1] if exc_info else None
    record = hint.get("log_record")
    stand_in = reportable(error) if error is not None else None
    if stand_in is error:
        # The traceback quotes nothing, but a log call may pass another error.
        stand_in = logged_stand_in(record) if record else None
        if stand_in is not None:
            event["logentry"] = {"message": str(stand_in)}
            event.pop("extra", None)
        return
    # The error itself comes last; the ones before it are its chain, and the
    # mechanism only says how they were linked.
    values = (event.get("exception") or {}).get("values") or [{}]
    exception: dict[str, Any] = {
        "type": type(stand_in).__name__,
        "module": type(stand_in).__module__,
        "value": str(stand_in),
    }
    if stacktrace := values[-1].get("stacktrace"):
        exception["stacktrace"] = stacktrace
    if mechanism := values[-1].get("mechanism"):
        exception["mechanism"] = {
            key: mechanism[key] for key in ("type", "handled") if key in mechanism
        }
    event["exception"] = {"values": [exception]}
    # A log call may have put the error into its message, arguments or `extra`.
    if "logentry" in event:
        event["logentry"] = {"message": str(stand_in)}
    if record:
        event.pop("extra", None)


def _scrub_breadcrumb(crumb: Breadcrumb, hint: BreadcrumbHint) -> Breadcrumb:
    """A log record is kept as a breadcrumb of every later event in its scope."""
    record = hint.get("log_record")
    stand_in = logged_stand_in(record) if record else None
    if stand_in is not None:
        crumb["message"] = str(stand_in)
        crumb.pop("data", None)
    return crumb


def _scrubbing(before_send: BeforeSend | None) -> BeforeSend:
    """`before_send` of the caller first, so what it returns is scrubbed too."""

    def scrub_and_send(event: Event, hint: Hint) -> Event | None:
        edited = before_send(event, hint) if before_send else event
        if edited is not None:
            _scrub_event(edited, hint)
            # The task id in a worker, as in the log lines.
            if request_id := get_request_id():
                edited.setdefault("tags", {})["request_id"] = request_id
        return edited

    return scrub_and_send


def init_sentry(
    *,
    disabled_integrations: Sequence[Integration] = (),
    before_send: BeforeSend | None = None,
    before_send_span: BeforeSendSpan | None = None,
) -> None:
    """
    Initialize the Sentry client once using environment variables.

    Call it before the application is built: the Starlette and FastAPI
    integrations patch classes the middleware stack and the routes are made of.

    `disabled_integrations`, `before_send` and `before_send_span` are
    for a process whose requests carry what no event may hold: the first
    turns off more integrations Sentry would enable by itself, the other two edit
    every error and every span before it leaves (a span can be edited, never
    dropped). An error is scrubbed
    after `before_send`, with or without one.
    """
    global _sentry_initialized

    if _sentry_initialized:
        return

    if config.app.DEBUG or getattr(config.app, "TESTING", False):
        logger.info("DEBUG/TESTING enabled. Skipping Sentry initialization.")
        return

    if not config.sentry.SENTRY_ENABLED or not config.sentry.SENTRY_DSN:
        logger.info("Sentry disabled or DSN empty. Skipping Sentry initialization.")
        return

    sentry_sdk.init(
        dsn=config.sentry.SENTRY_DSN,
        environment=config.sentry.SENTRY_ENV,
        release=config.app.VERSION,
        data_collection=DATA_COLLECTION,
        max_request_body_size="never",
        integrations=[
            # `level` sends every record at or above it to Sentry Logs with its
            # arguments and `extra`, past `before_send` and `before_breadcrumb`:
            # logs ship from the container, never to Sentry. INFO and up stay scrubbed
            # breadcrumbs, and only CRITICAL and up become events.
            LoggingIntegration(
                level=None,
                breadcrumb_level=logging.INFO,
                event_level=logging.CRITICAL,
            ),
            # No status code is a failure by itself: the exception handlers and
            # middlewares report what is one. The default would file an event
            # per 503 a probe answers and a second one per InfrastructureException.
            StarletteIntegration(failed_request_status_codes=set()),
            FastApiIntegration(failed_request_status_codes=set()),
        ],
        # aiohttp breadcrumbs and spans carry the full URL, and a third-party API
        # may take its token there; trace headers would also go out to it.
        disabled_integrations=[AioHttpIntegration(), *disabled_integrations],
        # The other HTTP integrations send trace headers to every host by default.
        trace_propagation_targets=[],
        before_send=_scrubbing(before_send),
        before_breadcrumb=_scrub_breadcrumb,
        before_send_span=before_send_span,
    )
    _sentry_initialized = True
    logger.info("Sentry initialized.")
