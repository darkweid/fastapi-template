from redis.asyncio import Redis

from src.core.auth.realm import AuthRealm
from src.core.errors.exceptions import UnauthorizedException
from src.core.redis.delete_if_value import delete_if_value

INVALID_CHALLENGE_MESSAGE = "Invalid or expired token."


class ActiveChallengeRegistry:
    """One live challenge per realm, purpose and identifier, taken once.

    The value is whatever proves a challenge current: a token's jti, the hash of an
    OTP. A wrong value consumes nothing, so a realm with a guessable value (a short
    code) must count failures itself.
    """

    def __init__(self, realm: AuthRealm) -> None:
        self._realm = realm

    async def store(
        self,
        purpose: str,
        identifier: str,
        value: str,
        ttl_seconds: int,
        redis_client: Redis,
        *,
        only_if_absent: bool = False,
    ) -> bool:
        """False only with `only_if_absent`, when another challenge is live: it stays."""
        stored = await redis_client.set(
            self._realm.keys.one_time(purpose, identifier),
            value,
            ex=ttl_seconds,
            nx=only_if_absent,
        )
        return bool(stored)

    async def is_live(
        self,
        purpose: str,
        identifier: str,
        value: str,
        redis_client: Redis,
    ) -> bool:
        """Whether `consume` would succeed now; it claims nothing."""
        live = await redis_client.get(self._realm.keys.one_time(purpose, identifier))
        return bool(live == value)

    async def consume(
        self,
        purpose: str,
        identifier: str,
        value: str | None,
        redis_client: Redis,
        *,
        also_delete: str | None = None,
    ) -> None:
        """Claim the live challenge for this caller, or raise.

        It is spent even if the caller's own work then fails. Every failure answers
        one error, so an attacker learns nothing from it. `also_delete` is a key
        that means nothing without the challenge.
        """
        if not value:
            raise UnauthorizedException(INVALID_CHALLENGE_MESSAGE)

        if not await delete_if_value(
            self._realm.keys.one_time(purpose, identifier),
            value,
            redis_client,
            also_delete=also_delete,
        ):
            raise UnauthorizedException(INVALID_CHALLENGE_MESSAGE)

    async def invalidate(
        self, purpose: str, identifier: str, redis_client: Redis
    ) -> None:
        """Retire the challenge whatever its value: a deleted account, a changed
        password."""
        await redis_client.delete(self._realm.keys.one_time(purpose, identifier))

    async def retire(
        self, purpose: str, identifier: str, value: str, redis_client: Redis
    ) -> None:
        """Retire the challenge only while it is `value`: a newer one stays live."""
        await delete_if_value(
            self._realm.keys.one_time(purpose, identifier), value, redis_client
        )
