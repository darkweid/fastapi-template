import asyncio
from collections.abc import Callable

import pytest
from redis.asyncio import Redis
from redis.exceptions import MaxConnectionsError, TimeoutError

from src.core.redis.pool import redis_deadline
from src.main.config import config


async def test_a_burst_above_the_pool_size_is_served(
    real_redis: Redis, redis_client_factory: Callable[[], Redis]
) -> None:
    """Each command here used to be a 500 once the pool's connections were taken."""
    client = redis_client_factory()

    answers = await asyncio.gather(*(client.incr("burst") for _ in range(300)))

    assert sorted(answers) == list(range(1, 301))
    # The observer's own connection is the extra one.
    connected = len(await real_redis.client_list())
    assert connected <= config.redis.REDIS_MAX_CONNECTIONS + 1


async def test_a_command_cut_by_its_deadline_leaves_no_reply_behind(
    real_redis: Redis,
    redis_client_factory: Callable[[], Redis],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A connection returned with its reply unread would hand one caller's value to
    the next. Two connections for six callers also cut callers still in the queue."""
    monkeypatch.setattr(config.redis, "REDIS_MAX_CONNECTIONS", 2)
    client = redis_client_factory()
    for number in range(6):
        await client.set(f"key:{number}", f"value:{number}")

    async def read(number: int) -> str | None:
        async with redis_deadline(0.05):
            return await client.get(f"key:{number}")

    await real_redis.client_pause(300)
    cut = await asyncio.gather(*map(read, range(6)), return_exceptions=True)
    await real_redis.client_unpause()

    assert {type(error) for error in cut} == {TimeoutError, MaxConnectionsError}
    for _ in range(3):
        values = await asyncio.gather(*(client.get(f"key:{n}") for n in range(6)))
        assert values == [f"value:{number}" for number in range(6)]
