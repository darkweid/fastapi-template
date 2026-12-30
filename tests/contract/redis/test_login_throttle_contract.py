import asyncio
from collections.abc import Callable
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from src.core.auth.session_issuance import LoginThrottle
from src.core.errors.exceptions import TooManyRequestsException
from src.user.auth.realm import USER_AUTH_REALM

LIMIT = 3
WINDOW_SECONDS = 600
THROTTLE = LoginThrottle(USER_AUTH_REALM, LIMIT, WINDOW_SECONDS)


@pytest.fixture
def email() -> str:
    return f"{uuid4().hex}@example.com"


async def test_the_window_admits_the_limit_then_answers_the_wait(
    redis_backend: Redis, email: str
) -> None:
    """A refused attempt takes nothing, or the counter would grow for as long as
    the guessing goes on."""
    key = USER_AUTH_REALM.keys.login_failures(email)
    for _ in range(LIMIT):
        await THROTTLE.take(email, redis_backend)
    await redis_backend.expire(key, 42)

    with pytest.raises(TooManyRequestsException) as refusal:
        await THROTTLE.take(email, redis_backend)

    assert 41 <= refusal.value.retry_after <= 42
    assert await redis_backend.get(key) == str(LIMIT)


async def test_a_full_window_admits_nobody_in_its_last_half_second(
    redis_backend: Redis, email: str
) -> None:
    """TTL reads 0 there while the key still exists, and 0 is the admitted answer."""
    key = USER_AUTH_REALM.keys.login_failures(email)
    # A stalled runner may outlive the key, and that attempt is rightly admitted.
    for _ in range(20):
        await redis_backend.set(key, str(LIMIT), px=450)
        try:
            await THROTTLE.take(email, redis_backend)
        except TooManyRequestsException as refusal:
            assert refusal.retry_after == 1
            return
    pytest.fail("every attempt was admitted")


async def test_only_the_first_slot_starts_the_window(
    redis_backend: Redis, email: str
) -> None:
    key = USER_AUTH_REALM.keys.login_failures(email)
    await THROTTLE.take(email, redis_backend)
    assert WINDOW_SECONDS - 5 <= await redis_backend.ttl(key) <= WINDOW_SECONDS

    await redis_backend.expire(key, 42)
    await THROTTLE.take(email, redis_backend)

    assert await redis_backend.ttl(key) <= 42


@pytest.mark.parametrize("taken", [1, LIMIT])
async def test_a_counter_without_a_ttl_gets_one(
    redis_backend: Redis, email: str, taken: int
) -> None:
    """Without it a full counter would lock the account out for good."""
    key = USER_AUTH_REALM.keys.login_failures(email)
    await redis_backend.set(key, str(taken))

    if taken == LIMIT:
        with pytest.raises(TooManyRequestsException) as refusal:
            await THROTTLE.take(email, redis_backend)
        assert refusal.value.retry_after == WINDOW_SECONDS
    else:
        await THROTTLE.take(email, redis_backend)

    assert await redis_backend.ttl(key) > 0


async def test_a_slot_given_back_can_be_taken_again(
    redis_backend: Redis, email: str
) -> None:
    key = USER_AUTH_REALM.keys.login_failures(email)
    for _ in range(LIMIT):
        await THROTTLE.take(email, redis_backend)
    await redis_backend.expire(key, 42)

    await THROTTLE.give_back(email, redis_backend)

    assert await redis_backend.get(key) == str(LIMIT - 1)
    assert 0 < await redis_backend.ttl(key) <= 42
    await THROTTLE.take(email, redis_backend)


@pytest.mark.parametrize("counter", [None, "0"])
async def test_giving_back_goes_no_lower_than_zero(
    redis_backend: Redis, email: str, counter: str | None
) -> None:
    """A sign-in clears the counter while other attempts still hold slots."""
    key = USER_AUTH_REALM.keys.login_failures(email)
    if counter is not None:
        await redis_backend.set(key, counter, ex=60)

    await THROTTLE.give_back(email, redis_backend)

    assert await redis_backend.get(key) == counter


async def test_parallel_attempts_share_one_limit(
    real_redis: Redis, redis_client_factory: Callable[[], Redis], email: str
) -> None:
    results = await asyncio.gather(
        *(THROTTLE.take(email, redis_client_factory()) for _ in range(12)),
        return_exceptions=True,
    )

    assert sum(result is None for result in results) == LIMIT
    assert all(
        isinstance(result, TooManyRequestsException)
        for result in results
        if result is not None
    )
