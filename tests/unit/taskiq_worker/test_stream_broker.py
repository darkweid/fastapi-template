import asyncio
from collections.abc import AsyncIterator
import logging
from unittest.mock import AsyncMock, MagicMock

import pytest
from redis import exceptions as redis_exc

from taskiq_worker import stream_broker
from taskiq_worker.stream_broker import ReconnectingStreamBroker


@pytest.fixture
async def broker(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[ReconnectingStreamBroker]:
    monkeypatch.setattr(stream_broker, "RECONNECT_DELAY_SECONDS", 0)
    broker = ReconnectingStreamBroker(url="redis://127.0.0.1:1/0")
    monkeypatch.setattr(broker, "_degradation", MagicMock())
    monkeypatch.setattr(broker, "_declare_consumer_group", AsyncMock())
    monkeypatch.setattr(broker, "_read_new", AsyncMock(return_value=[]))
    monkeypatch.setattr(broker, "_reclaim_idle", AsyncMock(return_value=[]))
    yield broker
    await broker.shutdown()


def entry(data: bytes) -> list[tuple[str, dict[bytes, bytes]]]:
    return [("1-0", {b"data": data})]


@pytest.mark.parametrize(
    "error",
    [
        redis_exc.ConnectionError("Connection closed by server."),
        redis_exc.TimeoutError("Timeout reading from socket"),
        redis_exc.ReadOnlyError("You can't write against a read only replica."),
        redis_exc.ResponseError("NOGROUP No such key 'taskiq' or consumer group"),
        redis_exc.ResponseError("UNBLOCKED force unblock from blocking operation"),
    ],
    ids=lambda error: str(error).split()[0],
)
async def test_an_outage_is_waited_out_with_one_line_at_each_end(
    broker: ReconnectingStreamBroker, error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    """A raised error ends the worker process and every task running in it."""
    broker._read_new.side_effect = [error, error, entry(b"task")]  # type: ignore[attr-defined]  # noqa: SLF001
    broker._reclaim_idle.side_effect = [error, []]  # type: ignore[attr-defined]  # noqa: SLF001

    with caplog.at_level(logging.INFO, logger=stream_broker.__name__):
        message = await asyncio.wait_for(anext(broker.listen()), timeout=5)

    assert message.data == b"task"
    assert [record.levelname for record in caplog.records] == ["ERROR", "INFO"]
    assert broker._degradation.report_degraded.call_count == 3  # type: ignore[attr-defined]  # noqa: SLF001
    broker._degradation.report_recovered.assert_called()  # type: ignore[attr-defined]  # noqa: SLF001


async def test_the_group_is_created_again_after_an_outage(
    broker: ReconnectingStreamBroker,
) -> None:
    """A Redis that came back empty has none, and it may still be away at the time."""
    away = redis_exc.ConnectionError("refused")
    broker._read_new.side_effect = [away, entry(b"task")]  # type: ignore[attr-defined]  # noqa: SLF001
    broker._declare_consumer_group.side_effect = [away, None]  # type: ignore[attr-defined]  # noqa: SLF001

    message = await asyncio.wait_for(anext(broker.listen()), timeout=5)

    assert message.data == b"task"
    assert broker._declare_consumer_group.await_count == 2  # type: ignore[attr-defined]  # noqa: SLF001


async def test_any_other_error_ends_the_listener(
    broker: ReconnectingStreamBroker,
) -> None:
    broker._read_new.side_effect = redis_exc.ResponseError("WRONGTYPE")  # type: ignore[attr-defined]  # noqa: SLF001

    with pytest.raises(redis_exc.ResponseError, match="WRONGTYPE"):
        await asyncio.wait_for(anext(broker.listen()), timeout=5)


async def test_messages_read_before_a_failed_reclaim_are_delivered(
    broker: ReconnectingStreamBroker,
) -> None:
    """They are pending already: dropped here, they wait ten minutes for a reclaim."""
    broker._read_new.return_value = entry(b"task")  # type: ignore[attr-defined]  # noqa: SLF001
    broker._reclaim_idle.side_effect = redis_exc.ConnectionError("lost")  # type: ignore[attr-defined]  # noqa: SLF001

    message = await asyncio.wait_for(anext(broker.listen()), timeout=5)

    assert message.data == b"task"


async def test_an_entry_that_is_not_a_task_is_dropped_once_redis_answers(
    broker: ReconnectingStreamBroker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Raised or left pending, it ends one worker process after another."""
    ack = AsyncMock(side_effect=[redis_exc.ConnectionError("lost"), None, None])
    monkeypatch.setattr(broker, "_ack_generator", MagicMock(return_value=ack))
    foreign: list[tuple[str, dict[bytes, bytes]]] = [("1-0", {b"x": b"1"})]
    broker._read_new.side_effect = [foreign, foreign, entry(b"task")]  # type: ignore[attr-defined]  # noqa: SLF001

    message = await asyncio.wait_for(anext(broker.listen()), timeout=5)

    assert message.data == b"task"
    assert ack.await_count == 2
    dropped = [r for r in caplog.records if "no task" in r.getMessage()]
    assert [r.levelname for r in dropped] == ["CRITICAL", "CRITICAL"]


async def test_a_shutdown_does_not_wait_for_the_next_attempt(
    broker: ReconnectingStreamBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stream_broker, "RECONNECT_DELAY_SECONDS", 3600)
    failed = asyncio.Event()

    async def fail(_redis: object) -> None:
        failed.set()
        raise redis_exc.ConnectionError("refused")

    monkeypatch.setattr(broker, "_read_new", fail)
    waiting = asyncio.create_task(anext(broker.listen()))
    await failed.wait()
    await asyncio.sleep(0)
    waiting.cancel()

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(waiting, timeout=5)
