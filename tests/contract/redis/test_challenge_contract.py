import asyncio
from collections.abc import Callable
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from src.core.auth.challenges import ActiveChallengeRegistry
from src.core.errors.exceptions import UnauthorizedException
from src.user.auth.realm import USER_AUTH_REALM, VERIFICATION_PURPOSE

REGISTRY = ActiveChallengeRegistry(USER_AUTH_REALM)
TTL_SECONDS = 300


async def _issued(redis_client: Redis) -> tuple[str, str]:
    identifier = f"{uuid4().hex}@example.com"
    value = uuid4().hex
    await REGISTRY.store(
        VERIFICATION_PURPOSE, identifier, value, TTL_SECONDS, redis_client
    )
    return identifier, value


async def test_a_challenge_is_taken_once(redis_backend: Redis) -> None:
    """A verification link that works twice lets whoever saw it once act again."""
    identifier, value = await _issued(redis_backend)

    await REGISTRY.consume(VERIFICATION_PURPOSE, identifier, value, redis_backend)

    with pytest.raises(UnauthorizedException):
        await REGISTRY.consume(VERIFICATION_PURPOSE, identifier, value, redis_backend)
    key = USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, identifier)
    assert await redis_backend.exists(key) == 0


async def test_a_wrong_value_consumes_nothing(redis_backend: Redis) -> None:
    """Anyone presenting a stale value must not retire the challenge the owner is
    still waiting on - that is why the script compares before it deletes."""
    identifier, value = await _issued(redis_backend)

    with pytest.raises(UnauthorizedException):
        await REGISTRY.consume(VERIFICATION_PURPOSE, identifier, "stale", redis_backend)

    await REGISTRY.consume(VERIFICATION_PURPOSE, identifier, value, redis_backend)


async def test_a_match_deletes_the_second_key_with_the_challenge(
    redis_backend: Redis,
) -> None:
    """Deleted by a call of its own, the key would survive a failure in between."""
    identifier, value = await _issued(redis_backend)
    beside = f"beside:{identifier}"
    await redis_backend.zadd(beside, {"owner": 1})

    await REGISTRY.consume(
        VERIFICATION_PURPOSE, identifier, value, redis_backend, also_delete=beside
    )

    key = USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, identifier)
    assert await redis_backend.exists(key, beside) == 0


async def test_a_mismatch_deletes_neither_key(redis_backend: Redis) -> None:
    """A stale link must not reset what is counted against the address."""
    identifier, _ = await _issued(redis_backend)
    beside = f"beside:{identifier}"
    await redis_backend.zadd(beside, {"owner": 1})

    with pytest.raises(UnauthorizedException):
        await REGISTRY.consume(
            VERIFICATION_PURPOSE, identifier, "stale", redis_backend, also_delete=beside
        )

    key = USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, identifier)
    assert await redis_backend.exists(key, beside) == 2


async def test_a_second_key_that_does_not_exist_changes_nothing(
    redis_backend: Redis,
) -> None:
    """The count may have expired before its link."""
    identifier, value = await _issued(redis_backend)

    await REGISTRY.consume(
        VERIFICATION_PURPOSE,
        identifier,
        value,
        redis_backend,
        also_delete=f"beside:{identifier}",
    )

    key = USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, identifier)
    assert await redis_backend.exists(key) == 0


async def test_issuing_again_retires_the_previous_value(redis_backend: Redis) -> None:
    """Only the newest link a user received may work."""
    identifier, first = await _issued(redis_backend)
    second = uuid4().hex
    await REGISTRY.store(
        VERIFICATION_PURPOSE, identifier, second, TTL_SECONDS, redis_backend
    )

    with pytest.raises(UnauthorizedException):
        await REGISTRY.consume(VERIFICATION_PURPOSE, identifier, first, redis_backend)
    await REGISTRY.consume(VERIFICATION_PURPOSE, identifier, second, redis_backend)


async def test_a_challenge_expires_with_its_ttl(redis_backend: Redis) -> None:
    """The expiry is the only thing that ends an unused link."""
    identifier, _ = await _issued(redis_backend)

    key = USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, identifier)
    assert 0 < await redis_backend.ttl(key) <= TTL_SECONDS


async def test_concurrent_consumes_let_exactly_one_through(
    real_redis: Redis, redis_client_factory: Callable[[], Redis]
) -> None:
    """Two requests holding one link must not both verify, reset or log in."""
    identifier, value = await _issued(real_redis)

    results = await asyncio.gather(
        *(
            REGISTRY.consume(
                VERIFICATION_PURPOSE, identifier, value, redis_client_factory()
            )
            for _ in range(8)
        ),
        return_exceptions=True,
    )

    assert sum(result is None for result in results) == 1
    assert all(
        isinstance(result, UnauthorizedException)
        for result in results
        if result is not None
    )


async def test_storing_only_if_absent_keeps_the_live_challenge(
    redis_backend: Redis,
) -> None:
    """A retried mail task must not end the link of a newer send, nor shorten it."""
    identifier, live = await _issued(redis_backend)
    key = USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, identifier)

    stored = await REGISTRY.store(
        VERIFICATION_PURPOSE, identifier, "late", 1, redis_backend, only_if_absent=True
    )

    assert stored is False
    assert await redis_backend.get(key) == live
    assert await redis_backend.ttl(key) > 1


async def test_storing_only_if_absent_stores_when_nothing_is_live(
    redis_backend: Redis,
) -> None:
    identifier = f"{uuid4().hex}@example.com"

    assert await REGISTRY.store(
        VERIFICATION_PURPOSE,
        identifier,
        "value",
        TTL_SECONDS,
        redis_backend,
        only_if_absent=True,
    )
    await REGISTRY.consume(VERIFICATION_PURPOSE, identifier, "value", redis_backend)


async def test_retiring_ends_only_the_named_challenge(redis_backend: Redis) -> None:
    """A failed send cleans up after itself, not after the send that replaced it."""
    identifier, value = await _issued(redis_backend)
    key = USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, identifier)

    await REGISTRY.retire(VERIFICATION_PURPOSE, identifier, "older", redis_backend)
    assert await redis_backend.get(key) == value

    await REGISTRY.retire(VERIFICATION_PURPOSE, identifier, value, redis_backend)
    assert await redis_backend.exists(key) == 0


async def test_only_the_live_value_is_live_and_asking_spends_nothing(
    redis_backend: Redis,
) -> None:
    """A mistyped password beside a valid link must leave the link usable."""
    identifier, value = await _issued(redis_backend)

    assert await REGISTRY.is_live(
        VERIFICATION_PURPOSE, identifier, value, redis_backend
    )
    assert not await REGISTRY.is_live(
        VERIFICATION_PURPOSE, identifier, "stale", redis_backend
    )

    await REGISTRY.consume(VERIFICATION_PURPOSE, identifier, value, redis_backend)
    assert not await REGISTRY.is_live(
        VERIFICATION_PURPOSE, identifier, value, redis_backend
    )
