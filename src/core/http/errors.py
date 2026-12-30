from src.core.errors.exceptions import InfrastructureException


class HttpTransportError(InfrastructureException):
    """No status came back, or the answer was refused.

    `message` is the fixed text an API client gets; `str(error)` and the log line
    name the failure. Carries the caller's operation name and the failure class only: the URL
    may hold a token, and aiohttp's own messages quote the URL and sometimes
    request headers. `request_sent` is False only when nothing was written to
    a connection, so repeating the request cannot duplicate it; `transient` is
    False when retrying cannot help. The defaults claim the least: possibly
    sent, not worth repeating.
    """

    def __init__(
        self,
        operation: str,
        reason: str = "unknown",
        *,
        request_sent: bool = True,
        transient: bool = False,
    ) -> None:
        super().__init__(
            "An external service request failed.",
            {"operation": operation, "reason": reason},
        )
        self.operation = operation
        self.reason = reason
        self.request_sent = request_sent
        self.transient = transient

    def __str__(self) -> str:
        return f"{self.operation}: {self.reason}"
