from collections.abc import Callable
from threading import Lock
import time

from redis.exceptions import MaxConnectionsError
import sentry_sdk

DEFAULT_COOLDOWN_MS = 5 * 60_000
DEFAULT_RECOVERY_QUIET_MS = 60_000


def _monotonic_ms() -> int:
    return int(time.monotonic() * 1000)


def name_redis_problem(error: Exception) -> str:
    """A full pool needs more connections or fewer callers, not a look at Redis, so
    it is an issue of its own with its own cooldown."""
    if isinstance(error, MaxConnectionsError):
        return "Redis connection pool is full"
    return "Redis is degraded"


class RedisDegradationReporter:
    """
    Report Redis degradation to Sentry with a cooldown and a paired recovery notice.

    Degraded infrastructure that does not raise is the one case where a manual
    capture_message is allowed; the cooldown keeps a flapping Redis from
    flooding Sentry, and the recovery message closes the incident with its
    duration.

    A success closes the incident only once no failure has been seen for
    `recovery_quiet_ms`. A Redis at the edge of maxmemory refuses one write and
    accepts the next; closing on the first success also resets the cooldown, so
    every refusal after it would file a fresh report at once: a pair per flap.
    """

    def __init__(
        self,
        component: str,
        *,
        cooldown_ms: int = DEFAULT_COOLDOWN_MS,
        recovery_quiet_ms: int = DEFAULT_RECOVERY_QUIET_MS,
        clock: Callable[[], int] = _monotonic_ms,
    ) -> None:
        self._component = component
        self._cooldown_ms = cooldown_ms
        self._recovery_quiet_ms = recovery_quiet_ms
        self._clock = clock
        self._lock = Lock()
        self._degraded_since_ms: int | None = None
        self._last_failure_ms: int | None = None
        self._failure_count = 0
        self._last_report_ms: dict[str, int] = {}

    def report_degraded(self, error: Exception) -> None:
        problem = name_redis_problem(error)
        with self._lock:
            # Read under the lock, or a stale timestamp could overwrite a newer one.
            now_ms = self._clock()
            self._last_failure_ms = now_ms
            self._failure_count += 1
            if self._degraded_since_ms is None:
                self._degraded_since_ms = now_ms
            last_report_ms = self._last_report_ms.get(problem)
            if (
                last_report_ms is not None
                and now_ms - last_report_ms < self._cooldown_ms
            ):
                return
            self._last_report_ms[problem] = now_ms

        # The message carries no state, so each problem of a component is one issue.
        sentry_sdk.capture_message(
            f"[{self._component}] {problem}",
            level="error",
            tags={
                "redis.component": self._component,
                "redis.error": type(error).__name__,
            },
        )

    def report_recovered(self) -> None:
        with self._lock:
            now_ms = self._clock()
            degraded_since_ms = self._degraded_since_ms
            last_failure_ms = self._last_failure_ms
            if degraded_since_ms is None or last_failure_ms is None:
                return
            if now_ms - last_failure_ms < self._recovery_quiet_ms:
                return
            failure_count = self._failure_count
            self._degraded_since_ms = None
            self._last_failure_ms = None
            self._failure_count = 0
            self._last_report_ms = {}

        # Reported a quiet window after the last failure, so the event places
        # the incident relative to itself instead of to its own timestamp.
        sentry_sdk.capture_message(
            f"[{self._component}] Redis recovered",
            level="info",
            tags={"redis.component": self._component},
            contexts={
                "redis_degradation": {
                    "failure_count": failure_count,
                    "first_failure_ms_ago": now_ms - degraded_since_ms,
                    "last_failure_ms_ago": now_ms - last_failure_ms,
                }
            },
        )
