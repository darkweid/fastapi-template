import asyncio
from collections.abc import Awaitable
from unittest.mock import AsyncMock, Mock

import pytest

from src.core.utils import retry as retry_module
from src.core.utils.retry import with_retries
from tests.helpers.logs import capture_logger


class SyncCounter:
    def __init__(self, fail_times: int, result: int) -> None:
        self.calls = 0
        self.fail_times = fail_times
        self.result = result

    def run(self) -> int:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ValueError("fail")
        return self.result


class AsyncCounter:
    def __init__(self, fail_times: int, result: int) -> None:
        self.calls = 0
        self.fail_times = fail_times
        self.result = result

    async def run(self) -> int:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise ValueError("fail")
        return self.result


def test_with_retries_sync_success(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep_mock = Mock()
    monkeypatch.setattr("src.core.utils.retry.time.sleep", sleep_mock)

    counter = SyncCounter(fail_times=2, result=7)
    wrapped = with_retries(ValueError, max_attempts=3, delay=1)(counter.run)

    result = wrapped()

    assert result == 7
    assert counter.calls == 3
    assert sleep_mock.call_count == 2


@pytest.mark.asyncio
async def test_with_retries_async_success(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep_mock = AsyncMock()
    monkeypatch.setattr("src.core.utils.retry.asyncio.sleep", sleep_mock)

    counter = AsyncCounter(fail_times=1, result=5)
    wrapped = with_retries(ValueError, max_attempts=2, delay=1)(counter.run)

    result = await wrapped()

    assert result == 5
    assert counter.calls == 2
    sleep_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_with_retries_async_raises_after_max(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleep_mock = AsyncMock()
    monkeypatch.setattr("src.core.utils.retry.asyncio.sleep", sleep_mock)

    counter = AsyncCounter(fail_times=3, result=1)
    wrapped = with_retries(ValueError, max_attempts=2, delay=1)(counter.run)

    with pytest.raises(ValueError, match="fail"):
        await wrapped()

    assert counter.calls == 2
    sleep_mock.assert_awaited_once()


@pytest.mark.parametrize("counter_class", [SyncCounter, AsyncCounter])
async def test_an_error_the_caller_did_not_name_is_not_retried(
    counter_class: type[SyncCounter | AsyncCounter],
) -> None:
    """A bug or a refusal repeated three times only hides behind the pauses."""
    counter = counter_class(fail_times=1, result=1)

    with pytest.raises(ValueError, match="fail"):
        outcome = with_retries((TimeoutError, ConnectionError))(counter.run)()
        if isinstance(outcome, Awaitable):
            await outcome

    assert counter.calls == 1


@pytest.mark.parametrize("counter_class", [SyncCounter, AsyncCounter])
@pytest.mark.parametrize(
    ("random_value", "pauses"), [(0.0, [1.0, 2.0]), (0.5, [1.5, 3.0])]
)
async def test_the_pause_grows_and_is_spread(
    counter_class: type[SyncCounter | AsyncCounter],
    random_value: float,
    pauses: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Callers that failed together must not all come back at the same moment."""
    slept: list[float] = []
    monkeypatch.setattr("src.core.utils.retry.time.sleep", slept.append)
    monkeypatch.setattr(
        "src.core.utils.retry.asyncio.sleep", AsyncMock(side_effect=slept.append)
    )
    counter = counter_class(fail_times=2, result=1)

    outcome = with_retries(ValueError, delay=2, rng=lambda: random_value)(counter.run)()
    if isinstance(outcome, Awaitable):
        await outcome

    assert slept == pauses


async def test_a_cancelled_call_is_not_repeated() -> None:
    calls: list[int] = []

    async def cancelled() -> None:
        calls.append(1)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await with_retries(Exception)(cancelled)()

    assert calls == [1]


@pytest.mark.parametrize("max_attempts", [0, -1])
def test_a_function_that_would_never_run_is_refused(max_attempts: int) -> None:
    """It used to return None without a call."""
    with pytest.raises(ValueError, match="max_attempts"):
        with_retries(ValueError, max_attempts=max_attempts)


@pytest.mark.parametrize("kind", ["sync", "async"])
async def test_with_retries_logs_no_error_text(
    kind: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("src.core.utils.retry.time.sleep", Mock())
    monkeypatch.setattr("src.core.utils.retry.asyncio.sleep", AsyncMock())
    counter = (
        SyncCounter(fail_times=2, result=1)
        if kind == "sync"
        else AsyncCounter(fail_times=2, result=1)
    )

    with (
        capture_logger(caplog, retry_module.logger),
        pytest.raises(ValueError, match="fail"),
    ):
        outcome = with_retries(ValueError, max_attempts=2, delay=0)(counter.run)()
        if isinstance(outcome, Awaitable):
            await outcome

    assert "ValueError" in caplog.text
    assert "fail\n" not in caplog.text.replace("Failed", "")
