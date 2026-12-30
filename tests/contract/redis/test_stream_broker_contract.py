import asyncio
from collections.abc import AsyncIterator

import pytest
from redis.asyncio import Redis
from taskiq import AckableMessage, BrokerMessage

from src.main.config import config
from taskiq_worker import stream_broker
from taskiq_worker.stream_broker import ReconnectingStreamBroker

READ_TIMEOUT_SECONDS = 20


@pytest.fixture
async def broker(
    real_redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[ReconnectingStreamBroker]:
    monkeypatch.setattr(stream_broker, "RECONNECT_DELAY_SECONDS", 0.05)
    broker = ReconnectingStreamBroker(
        url=config.redis.tasks_dsn, consumer_id="0", xread_block=50
    )
    await broker.startup()
    yield broker
    await broker.shutdown()


async def send(broker: ReconnectingStreamBroker, *payloads: bytes) -> None:
    for payload in payloads:
        await broker.kick(
            BrokerMessage(task_id="id", task_name="probe", message=payload, labels={})
        )


async def read(messages: AsyncIterator[AckableMessage]) -> bytes:
    message = await asyncio.wait_for(anext(messages), READ_TIMEOUT_SECONDS)
    return message.data


async def test_a_dropped_connection_neither_ends_nor_repeats_the_listening(
    broker: ReconnectingStreamBroker, real_redis: Redis
) -> None:
    """The first message is still running here when the connection drops."""
    messages = broker.listen()
    await send(broker, b"running")
    assert await read(messages) == b"running"

    reading = asyncio.create_task(read(messages))
    await asyncio.sleep(0.1)
    await real_redis.client_kill_filter(_type="normal", skipme=True)
    await asyncio.sleep(0.1)
    await send(broker, b"next")

    assert await reading == b"next"
    await messages.aclose()


async def test_a_redis_that_lost_its_data_is_listened_to_again(
    broker: ReconnectingStreamBroker, real_redis: Redis
) -> None:
    messages = broker.listen()
    reading = asyncio.create_task(read(messages))
    await asyncio.sleep(0.1)
    await real_redis.flushall()
    await send(broker, b"after the flush")

    assert await reading == b"after the flush"
    await messages.aclose()


async def test_a_demoted_redis_is_listened_to_again(
    broker: ReconnectingStreamBroker, real_redis: Redis
) -> None:
    """A blocked read is answered `UNBLOCKED`, not `READONLY`, at a failover."""
    broker.block = 10_000
    messages = broker.listen()
    reading = asyncio.create_task(read(messages))
    await asyncio.sleep(0.2)
    try:
        await real_redis.execute_command("REPLICAOF", "127.0.0.1", "1")
        await asyncio.sleep(0.2)
    finally:
        await real_redis.execute_command("REPLICAOF", "NO", "ONE")
    await send(broker, b"after the failover")

    assert await reading == b"after the failover"
    await messages.aclose()


async def test_an_entry_without_a_task_is_acked(
    broker: ReconnectingStreamBroker,
) -> None:
    async with Redis(connection_pool=broker.connection_pool) as redis:
        await redis.xadd(broker.queue_name, {"x": "1"})
        await send(broker, b"task")
        messages = broker.listen()

        assert await read(messages) == b"task"
        pending = await redis.xpending(broker.queue_name, broker.consumer_group_name)
        assert pending["pending"] == 1
        await messages.aclose()


async def test_an_orphan_behind_a_long_pending_backlog_is_reclaimed(
    broker: ReconnectingStreamBroker,
) -> None:
    """One XAUTOCLAIM looks at ten times its count: a scan that always starts at the
    oldest entry never gets past messages that are pending and not idle yet."""
    broker.unacknowledged_batch_size = 2
    backlog = 50
    await send(broker, *[b"recent"] * backlog, b"orphan")
    async with Redis(connection_pool=broker.connection_pool) as redis:
        group = broker.consumer_group_name
        read_by_dead = await redis.xreadgroup(group, "dead", {broker.queue_name: ">"})
        orphan_id = read_by_dead[0][1][-1][0]
        await redis.xclaim(
            broker.queue_name, group, "dead", 0, [orphan_id], idle=3_600_000
        )
    messages = broker.listen()

    assert await read(messages) == b"orphan"
    await messages.aclose()
