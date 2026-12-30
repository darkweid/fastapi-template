import asyncio
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import Redis
from redis.exceptions import (
    ConnectionError,
    MaxConnectionsError,
    TimeoutError,
)

from src.core.redis.core import create_redis_client
from src.core.redis.pool import WaitingConnectionPool, redis_deadline
from src.main.config import config


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Redis:
    """One connection, never opened: the tests hold it and look at who waits."""
    monkeypatch.setattr(config.redis, "REDIS_MAX_CONNECTIONS", 1)
    client = create_redis_client("redis://localhost:6379/0")
    monkeypatch.setattr(client.connection_pool, "ensure_connection", AsyncMock())
    return client


async def test_a_caller_waits_for_a_busy_connection(client: Redis) -> None:
    """A burst above the pool size used to fail at once on a healthy Redis."""
    pool = client.connection_pool
    held = await pool.get_connection()
    waiter = asyncio.create_task(pool.get_connection())
    await asyncio.sleep(0)
    assert not waiter.done()

    await pool.release(held)

    assert await waiter is held


async def test_a_wait_that_runs_out_names_the_full_pool(client: Redis) -> None:
    pool = client.connection_pool
    await pool.get_connection()
    pool.timeout = 0.01

    with pytest.raises(MaxConnectionsError):
        await pool.get_connection()


async def test_a_failed_connect_is_not_a_full_pool(client: Redis) -> None:
    pool = client.connection_pool
    pool.ensure_connection = AsyncMock(side_effect=ConnectionError("refused"))

    with pytest.raises(ConnectionError) as raised:
        await pool.get_connection()

    assert not isinstance(raised.value, MaxConnectionsError)
    assert pool.can_get_connection()


async def test_a_cancelled_waiter_leaves_the_connection_to_the_next(
    client: Redis,
) -> None:
    pool = client.connection_pool
    held = await pool.get_connection()
    cancelled = asyncio.create_task(pool.get_connection())
    waiting = asyncio.create_task(pool.get_connection())
    await asyncio.sleep(0)

    # Released first, so the cancelled task is the one the pool has woken.
    await pool.release(held)
    cancelled.cancel()

    assert await asyncio.wait_for(waiting, 1) is held
    with pytest.raises(asyncio.CancelledError):
        await cancelled


async def test_a_deadline_tells_a_full_pool_from_a_slow_redis(client: Redis) -> None:
    pool = client.connection_pool
    held = await pool.get_connection()
    with pytest.raises(MaxConnectionsError):
        async with redis_deadline(0.01):
            await pool.get_connection()
    await pool.release(held)

    with pytest.raises(TimeoutError):
        async with redis_deadline(0.01):
            await pool.get_connection()
            await asyncio.sleep(1)


async def test_a_deadline_passes_an_outer_cancellation_on(client: Redis) -> None:
    """A client that went away is not a Redis failure to report."""
    pool = client.connection_pool
    await pool.get_connection()

    async def call() -> None:
        async with redis_deadline(5):
            await pool.get_connection()

    task = asyncio.create_task(call())
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task


async def test_closing_the_client_fails_its_waiters_at_once(client: Redis) -> None:
    """Left waiting, each takes a released connection and opens it again after the
    close."""
    pool = client.connection_pool
    held = await pool.get_connection()
    waiters = [asyncio.create_task(pool.get_connection()) for _ in range(2)]
    await asyncio.sleep(0)

    await client.aclose()
    await pool.release(held)

    async with asyncio.timeout(1):
        failures = await asyncio.gather(*waiters, return_exceptions=True)
    assert [type(failure) for failure in failures] == [ConnectionError] * 2


async def test_closing_the_client_closes_its_pool(
    client: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    disconnect = AsyncMock()
    monkeypatch.setattr(client.connection_pool, "disconnect", disconnect)

    await client.aclose()

    disconnect.assert_awaited_once()


@pytest.mark.parametrize(
    "url",
    [
        "redis://:hunter2@localhost:6379/3",
        "rediss://:hunter2@localhost:6379/3",
        "unix://:hunter2@/var/run/redis.sock?db=3",
    ],
)
def test_the_pool_keeps_every_connection_option(url: str) -> None:
    pool = create_redis_client(url).connection_pool

    assert isinstance(pool, WaitingConnectionPool)
    assert (pool.max_connections, pool.timeout) == (50, 5.0)
    options = pool.connection_kwargs
    assert options["password"] == "hunter2"
    assert options["db"] == 3
    assert options["decode_responses"] is True
    assert options["socket_timeout"] == options["socket_connect_timeout"] == 5.0
    assert options["health_check_interval"] == 30
    assert pool.make_connection().retry.get_retries() == 0
    assert "hunter2" not in repr(pool)
