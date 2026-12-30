import asyncio
from typing import Any

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from src.core.auth.send_throttle import claim_send_slot
from tests.fakes.redis import InMemoryRedis


async def test_a_claim_whose_reply_is_lost_is_taken_back(
    fake_redis: InMemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller never learns the owner, so nobody else could release it."""
    run_script = fake_redis.eval
    await fake_redis.zadd("sends", {"earlier": 1})

    async def lose_reply(*args: Any) -> None:
        await run_script(*args)
        await fake_redis.zadd("sends", {"another": 2})
        raise RedisConnectionError("reply lost")

    monkeypatch.setattr(fake_redis, "eval", lose_reply)

    with pytest.raises(RedisConnectionError, match="reply lost"):
        await claim_send_slot("sends", fake_redis, link_ttl_seconds=600)

    assert await fake_redis.zrange("sends", 0, -1) == ["another"]


async def test_a_claim_cancelled_before_its_reply_is_taken_back(
    fake_redis: InMemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second cancellation arrives while the release waits for Redis."""
    claimed, releasing, redis_answers = (asyncio.Event() for _ in range(3))
    run_script, remove = fake_redis.eval, fake_redis.zrem

    async def hang(*args: Any) -> None:
        await run_script(*args)
        claimed.set()
        await asyncio.Event().wait()

    async def slow_remove(*args: str) -> int:
        releasing.set()
        await redis_answers.wait()
        return await remove(*args)

    monkeypatch.setattr(fake_redis, "eval", hang)
    monkeypatch.setattr(fake_redis, "zrem", slow_remove)

    claim = asyncio.create_task(
        claim_send_slot("sends", fake_redis, link_ttl_seconds=600)
    )
    await claimed.wait()
    claim.cancel()
    await asyncio.wait_for(releasing.wait(), 5)
    claim.cancel()
    with pytest.raises(asyncio.CancelledError):
        await claim
    redis_answers.set()
    for _ in range(5):
        await asyncio.sleep(0)

    assert await fake_redis.exists("sends") == 0
