from collections.abc import Awaitable
from typing import Any, cast
from uuid import uuid4

from redis.asyncio import Redis

from src.core.auth.realm import AuthRealm
from src.core.auth.redis_scripts import (
    GIVE_BACK_LOGIN_SLOT_SCRIPT,
    TAKE_LOGIN_SLOT_SCRIPT,
)
from src.core.auth.tokens import create_access_token, create_refresh_token
from src.core.errors.exceptions import TooManyRequestsException
from src.core.schemas import TokenModel


async def issue_session_pair(
    *,
    realm: AuthRealm,
    subject_id: str,
    claims: dict[str, Any],
    redis_client: Redis,
    session_id: str | None = None,
) -> TokenModel:
    """
    Issue an access and a refresh token belonging to one logical session.

    The session id is generated here rather than inside each token issuer, so
    the pair cannot drift apart: two ids would leave a refresh token that
    rotates a session its access token never belonged to.
    """
    session_id = session_id or str(uuid4())
    token_claims = {**claims, "sub": subject_id}

    access_token = await create_access_token(
        token_claims, redis_client, realm=realm, session_id=session_id
    )
    refresh_token = await create_refresh_token(
        token_claims, redis_client, realm=realm, session_id=session_id
    )
    return TokenModel(access_token=access_token, refresh_token=refresh_token)


class LoginThrottle:
    """
    Window-scoped limit on the password checks of one login identifier.

    An attempt takes its slot before the password is hashed, so parallel guesses
    cannot all pass the limit before the first of them is counted. The caller
    gives the slot back when the attempt refused no password.
    """

    def __init__(self, realm: AuthRealm, limit: int, window_seconds: int) -> None:
        self._realm = realm
        self._limit = limit
        self._window_seconds = window_seconds

    async def take(self, identifier: str, redis_client: Redis) -> None:
        """Raises TooManyRequestsException when the window has no slot left."""
        retry_after = await cast(
            Awaitable[int],
            redis_client.eval(
                TAKE_LOGIN_SLOT_SCRIPT,
                1,  # Number of keys
                self._realm.keys.login_failures(identifier),
                str(self._limit),
                str(self._window_seconds),
            ),
        )
        if retry_after:
            raise TooManyRequestsException(
                "Too many failed login attempts.", retry_after=retry_after
            )

    async def give_back(self, identifier: str, redis_client: Redis) -> None:
        await cast(
            Awaitable[int],
            redis_client.eval(
                GIVE_BACK_LOGIN_SLOT_SCRIPT,
                1,  # Number of keys
                self._realm.keys.login_failures(identifier),
            ),
        )

    async def clear(self, identifier: str, redis_client: Redis) -> None:
        await redis_client.delete(self._realm.keys.login_failures(identifier))
