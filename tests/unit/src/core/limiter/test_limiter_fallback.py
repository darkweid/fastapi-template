import logging

import pytest

from src.core.limiter import fallback
from src.core.limiter.fallback import MAX_REMOVED_PER_CALL, InMemoryWindows
from tests.helpers.logs import capture_logger


def _hit(
    windows: InMemoryWindows,
    key: str,
    now_ms: int,
    *,
    window_ms: int = 1_000,
    times: int = 1,
) -> int:
    return windows.hit(key, times=times, window_ms=window_ms, now_ms=now_ms)


def test_a_window_admits_the_limit_then_answers_the_wait() -> None:
    windows = InMemoryWindows()

    assert [_hit(windows, "a", now, times=2) for now in (0, 100, 200, 999)] == [
        0,
        0,
        800,
        1,
    ]
    assert _hit(windows, "a", 1_000) == 0


def test_at_capacity_the_window_that_ends_first_makes_room(
    caplog: pytest.LogCaptureFixture,
) -> None:
    windows = InMemoryWindows(max_windows=2)
    _hit(windows, "long", 0, window_ms=9_000)
    _hit(windows, "short", 1)

    with capture_logger(caplog, fallback.logger):
        _hit(windows, "new", 2)

    assert set(windows._windows) == {"long", "new"}
    [record] = [r for r in caplog.records if r.name == fallback.logger.name]
    assert record.levelno == logging.WARNING
    assert "In-memory fallback capacity reached" in record.getMessage()


def test_one_call_removes_a_bounded_number_of_expired_windows() -> None:
    """Walking the whole table on every call would block the event loop exactly when
    Redis is down."""
    windows = InMemoryWindows()
    crowd = 2 * MAX_REMOVED_PER_CALL + 50
    for index in range(crowd):
        _hit(windows, f"old-{index}", 0)

    sizes = []
    for _ in range(3):
        _hit(windows, "live", 1_000, times=10)
        sizes.append(len(windows._windows))

    assert sizes == [crowd - MAX_REMOVED_PER_CALL + 1, 51, 1]
    assert len(windows._by_end) == 1


def test_a_window_reopened_before_its_removal_outlives_the_old_entry() -> None:
    """The expired one is still queued for removal behind the crowd."""
    windows = InMemoryWindows()
    for index in range(MAX_REMOVED_PER_CALL):
        _hit(windows, f"old-{index}", 0)
    _hit(windows, "z", 0)
    assert _hit(windows, "z", 1_000) == 0

    assert _hit(windows, "z", 1_001) == 999
    assert set(windows._windows) == {"z"}
