from collections.abc import Awaitable
from typing import NamedTuple, cast
from uuid import uuid4

from redis.asyncio import Redis

from src.core.auth.redis_scripts import CLAIM_SEND_SLOT_SCRIPT

SEND_INTERVAL_SECONDS = 15 * 60
# From this many sends in a day on, the next one waits for the link to expire.
BUSY_AFTER_SENDS = 5
DAY_SECONDS = 24 * 60 * 60


class ThrottleSlot(NamedTuple):
    """One claimed send. `owner` is what makes a release safe: the address may
    have been mailed by a newer send since."""

    key: str
    owner: str


async def claim_send_slot(
    key: str, redis_client: Redis, *, link_ttl_seconds: int
) -> ThrottleSlot | None:
    """
    Count one mailed link against its address, or answer None when it must wait.

    Every new link retires the previous one, so whoever keeps asking for them
    could keep the owner from using any. A busy address therefore waits out the
    lifetime of its live link instead of being refused for the day. The wait
    never exceeds a day.

    That holds only while the link works, so a flow that spends or retires it
    deletes the key (`AuthRedisKeyBuilder.link_sends`). Only the holder of the
    link or of the account may cause that: a request, or a link that did not
    decode, must never reset the count.
    """
    slot = ThrottleSlot(key, uuid4().hex)
    claimed = await cast(
        Awaitable[int],
        redis_client.eval(
            CLAIM_SEND_SLOT_SCRIPT,
            1,  # Number of keys
            slot.key,
            slot.owner,
            str(SEND_INTERVAL_SECONDS),
            str(max(link_ttl_seconds, SEND_INTERVAL_SECONDS)),
            str(BUSY_AFTER_SENDS),
            str(DAY_SECONDS),
        ),
    )
    return slot if claimed else None


async def release_send_slot(slot: ThrottleSlot, redis_client: Redis) -> None:
    """Uncount a send that failed. Newer claims of the address stay."""
    await redis_client.zrem(slot.key, slot.owner)
