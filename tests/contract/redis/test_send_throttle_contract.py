import asyncio
from collections.abc import Callable
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from src.core.auth.send_throttle import (
    BUSY_AFTER_SENDS,
    DAY_SECONDS,
    SEND_INTERVAL_SECONDS,
    ThrottleSlot,
    claim_send_slot,
    recount_send,
    release_send_slot,
)
from src.user.auth.realm import RESET_PASSWORD_PURPOSE, USER_AUTH_REALM

LINK_TTL_SECONDS = 180 * 60
MARGIN_SECONDS = 5


@pytest.fixture
def key() -> str:
    return USER_AUTH_REALM.keys.link_sends(
        RESET_PASSWORD_PURPOSE, f"{uuid4().hex}@example.com"
    )


async def _claim(
    key: str, client: Redis, link_ttl_seconds: int = LINK_TTL_SECONDS
) -> ThrottleSlot | None:
    return await claim_send_slot(key, client, link_ttl_seconds=link_ttl_seconds)


async def _sent(key: str, client: Redis, *seconds_ago: int) -> None:
    """Record earlier sends by the clock the script reads."""
    seconds, _ = await client.time()
    await client.zadd(
        key, {f"sent-{ago}": (int(seconds) - ago) * 1000 for ago in seconds_ago}
    )


async def test_an_address_gets_one_mail_per_interval(
    redis_backend: Redis, key: str
) -> None:
    assert await _claim(key, redis_backend) is not None
    assert await _claim(key, redis_backend) is None

    await redis_backend.delete(key)
    await _sent(key, redis_backend, SEND_INTERVAL_SECONDS - MARGIN_SECONDS)
    assert await _claim(key, redis_backend) is None

    await redis_backend.delete(key)
    await _sent(key, redis_backend, SEND_INTERVAL_SECONDS + MARGIN_SECONDS)
    assert await _claim(key, redis_backend) is not None


@pytest.mark.parametrize(
    ("last_sent", "claimed"),
    [
        (SEND_INTERVAL_SECONDS + MARGIN_SECONDS, False),
        (LINK_TTL_SECONDS - MARGIN_SECONDS, False),
        (LINK_TTL_SECONDS + MARGIN_SECONDS, True),
    ],
)
async def test_a_busy_address_waits_for_its_link_to_expire(
    redis_backend: Redis, key: str, last_sent: int, claimed: bool
) -> None:
    earlier = [last_sent + 60 * number for number in range(BUSY_AFTER_SENDS)]
    await _sent(key, redis_backend, *earlier)

    assert (await _claim(key, redis_backend) is not None) is claimed


async def test_a_send_older_than_a_day_no_longer_counts(
    redis_backend: Redis, key: str
) -> None:
    old = [DAY_SECONDS + MARGIN_SECONDS + number for number in range(BUSY_AFTER_SENDS)]
    await _sent(key, redis_backend, SEND_INTERVAL_SECONDS + MARGIN_SECONDS, *old)

    assert await _claim(key, redis_backend) is not None

    assert len(await redis_backend.zrange(key, 0, -1)) == 2
    assert DAY_SECONDS - 60 <= await redis_backend.ttl(key) <= DAY_SECONDS


async def test_a_short_lived_link_does_not_shorten_the_interval(
    redis_backend: Redis, key: str
) -> None:
    await _sent(key, redis_backend, *range(600, 600 + BUSY_AFTER_SENDS))

    assert await _claim(key, redis_backend, link_ttl_seconds=300) is None


async def test_a_failed_send_gives_back_its_own_claim_and_count(
    redis_backend: Redis, key: str
) -> None:
    earlier = [SEND_INTERVAL_SECONDS * number for number in range(2, BUSY_AFTER_SENDS)]
    await _sent(key, redis_backend, *earlier)
    failed = await _claim(key, redis_backend)
    assert failed is not None

    await release_send_slot(failed, redis_backend)
    newer = await _claim(key, redis_backend)
    assert newer is not None
    # A second failed run of the same mail finds the newer claim.
    await release_send_slot(failed, redis_backend)

    assert await _claim(key, redis_backend) is None
    sends = await redis_backend.zrange(key, 0, -1)
    assert len(sends) == len(earlier) + 1
    assert sends[-1] == newer.owner


async def test_a_recounted_send_waits_for_nothing_and_starts_the_wait_anew(
    redis_backend: Redis, key: str
) -> None:
    """Its mail is on the way whatever the address was sent meanwhile."""
    await _sent(key, redis_backend, *range(BUSY_AFTER_SENDS))
    slot = ThrottleSlot(key, "owner")

    await recount_send(slot, redis_backend)

    sends = await redis_backend.zrange(key, 0, -1)
    assert len(sends) == BUSY_AFTER_SENDS + 1
    assert slot.owner in sends
    assert DAY_SECONDS - 60 <= await redis_backend.ttl(key) <= DAY_SECONDS
    assert await _claim(key, redis_backend) is None


async def test_a_send_recounted_twice_counts_once_from_the_later_time(
    redis_backend: Redis, key: str
) -> None:
    """The failed run may have been unable to give its claim back."""
    await _sent(key, redis_backend, SEND_INTERVAL_SECONDS + MARGIN_SECONDS)
    slot = ThrottleSlot(key, f"sent-{SEND_INTERVAL_SECONDS + MARGIN_SECONDS}")

    await recount_send(slot, redis_backend)

    assert await redis_backend.zrange(key, 0, -1) == [slot.owner]
    assert await _claim(key, redis_backend) is None


async def test_parallel_requests_send_one_mail(
    real_redis: Redis, redis_client_factory: Callable[[], Redis], key: str
) -> None:
    results = await asyncio.gather(
        *(_claim(key, redis_client_factory()) for _ in range(8))
    )

    assert sum(slot is not None for slot in results) == 1
