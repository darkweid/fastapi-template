from dataclasses import dataclass, field
from heapq import heappop, heappush
from threading import Lock
from typing import Final

from loggers import get_logger

logger = get_logger(__name__)

# Around 35 MB per process with IPv6 keys.
MAX_WINDOWS: Final = 100_000
# A call adds one window at most, so removing more than that empties the table in
# time, while a crowd of windows that expire at once never stalls one request.
MAX_REMOVED_PER_CALL: Final = 100


@dataclass(slots=True)
class _Window:
    count: int
    expires_at_ms: int


@dataclass(slots=True)
class InMemoryWindows:
    """Rate-limit windows of this process, for as long as Redis does not answer."""

    max_windows: int = MAX_WINDOWS
    _windows: dict[str, _Window] = field(default_factory=dict)
    # The same windows by the time they end. An entry whose window has been
    # replaced since then is skipped.
    _by_end: list[tuple[int, str]] = field(default_factory=list)
    _lock: Lock = field(default_factory=Lock)

    def hit(self, key: str, *, times: int, window_ms: int, now_ms: int) -> int:
        """Count one call: 0 when it is admitted, else the milliseconds to wait."""
        with self._lock:
            self._remove_expired(now_ms)
            window = self._windows.get(key)
            if window is not None and window.expires_at_ms > now_ms:
                if window.count >= times:
                    return window.expires_at_ms - now_ms
                window.count += 1
                return 0

            if window is None and len(self._windows) >= self.max_windows:
                self._remove_first_to_end()
                logger.warning(
                    "[RateLimiter] In-memory fallback capacity reached (%s). "
                    "Evicting the oldest window to keep fallback state bounded.",
                    self.max_windows,
                )
            self._windows[key] = _Window(count=1, expires_at_ms=now_ms + window_ms)
            heappush(self._by_end, (now_ms + window_ms, key))
            return 0

    def _remove_expired(self, now_ms: int) -> None:
        for _ in range(MAX_REMOVED_PER_CALL):
            if not self._by_end or self._by_end[0][0] > now_ms:
                return
            self._remove_first_to_end()

    def _remove_first_to_end(self) -> None:
        expires_at_ms, key = heappop(self._by_end)
        window = self._windows.get(key)
        if window is not None and window.expires_at_ms == expires_at_ms:
            del self._windows[key]
