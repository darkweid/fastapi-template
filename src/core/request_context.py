from contextvars import ContextVar
import re
import uuid

# Set by the request-id middleware, and by the worker's receiver to the task id;
# the logging filter reads it.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# A client-controlled id lands in logs verbatim, so anything else is replaced.
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9-]{1,64}$")


def get_request_id() -> str | None:
    return request_id_var.get()


def resolve_request_id(inbound: str | None) -> str:
    """Echo a safe inbound id, generate uuid4().hex otherwise."""
    # fullmatch: `$` with match() accepts a trailing newline.
    if inbound is not None and _REQUEST_ID_PATTERN.fullmatch(inbound):
        return inbound
    return uuid.uuid4().hex
