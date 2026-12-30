import asyncio
from collections.abc import Awaitable
from contextlib import suppress
from typing import NamedTuple, cast
from uuid import uuid4

from redis.asyncio import Redis

from src.core.auth.challenges import ActiveChallengeRegistry
from src.core.auth.realm import AuthRealm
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

    Only the holder of the link or of the account may cause the count to be
    deleted: a request, or a link that did not decode, must never reset it.
    """
    slot = ThrottleSlot(key, uuid4().hex)
    try:
        claimed = await _count(
            slot,
            redis_client,
            interval_seconds=SEND_INTERVAL_SECONDS,
            busy_interval_seconds=max(link_ttl_seconds, SEND_INTERVAL_SECONDS),
        )
    except BaseException:
        # Redis may have counted it, and only this call knows the owner.
        await release_send_slot(slot, redis_client)
        raise
    return slot if claimed else None


async def recount_send(slot: ThrottleSlot, redis_client: Redis) -> None:
    """Count a send that is about to be mailed. Its claim may be gone: a failed
    run or a cancelled request released it, or the previous link was spent. One
    still there is not counted twice."""
    await _count(slot, redis_client, interval_seconds=0, busy_interval_seconds=0)


async def _count(
    slot: ThrottleSlot,
    redis_client: Redis,
    *,
    interval_seconds: int,
    busy_interval_seconds: int,
) -> int:
    return await cast(
        Awaitable[int],
        redis_client.eval(
            CLAIM_SEND_SLOT_SCRIPT,
            1,  # Number of keys
            slot.key,
            slot.owner,
            str(interval_seconds),
            str(busy_interval_seconds),
            str(BUSY_AFTER_SENDS),
            str(DAY_SECONDS),
        ),
    )


async def release_send_slot(slot: ThrottleSlot, redis_client: Redis) -> None:
    """Uncount a send that failed. Newer claims of the address stay.

    Never raises for Redis, and runs on when the caller is cancelled: a lost
    release keeps the address waiting for a mail nobody sends.
    """
    await asyncio.shield(_release(slot, redis_client))


async def retire_mailed_link(
    realm: AuthRealm, purpose: str, identifier: str, redis_client: Redis
) -> None:
    """End the live link of an address together with the count of its mails."""
    await ActiveChallengeRegistry(realm).invalidate(purpose, identifier, redis_client)
    await redis_client.delete(realm.keys.link_sends(purpose, identifier))


async def _release(slot: ThrottleSlot, redis_client: Redis) -> None:
    with suppress(Exception):
        await redis_client.zrem(slot.key, slot.owner)
