from dataclasses import dataclass
from typing import cast

from fastapi import Request
import jwt
from redis.asyncio import Redis

from src.core.auth.errors import RefreshTokenReuseError, TokenExpiredError
from src.core.auth.jwt_payload_schema import JWTPayload
from src.core.auth.realm import AuthRealm
from src.core.auth.token_helpers import (
    REUSE_DETECTED_MESSAGE,
    invalidate_session,
    is_replay_of_live_pair,
)
from src.core.auth.tokens import decode_token
from src.core.errors.exceptions import UnauthorizedException


@dataclass(frozen=True, slots=True)
class RefreshCredentials:
    token: str
    from_cookie: bool


@dataclass(frozen=True, slots=True)
class SessionIdentity:
    subject_id: str
    session_id: str


def read_refresh_credentials(
    request: Request, realm: AuthRealm
) -> RefreshCredentials | None:
    """Locate the refresh token: cookie first, Authorization header second.

    The source is read from the request, never declared by the client: otherwise a
    caller could skip the CSRF check while using the cookie the browser attached.
    """
    cookie_token = request.cookies.get(realm.refresh_cookie)
    if cookie_token:
        return RefreshCredentials(token=cookie_token, from_cookie=True)

    header_token = request.headers.get("Authorization")
    if header_token:
        return RefreshCredentials(token=header_token, from_cookie=False)

    return None


async def verify_jti(token: str, redis_client: Redis, realm: AuthRealm) -> JWTPayload:
    """Verify JWT claims and compare the token JTI against Redis state: a token rotated
    out or revoked fails here, unless `is_replay_of_live_pair` allows it.

    Expiry raises TokenExpiredError, whose own code tells a client to refresh;
    everything else answers the generic 401.
    """
    if isinstance(token, str) and token.lower().startswith("bearer "):
        token = token[7:].strip()

    try:
        payload_typed = cast(JWTPayload, decode_token(token, realm.secret))
    except jwt.ExpiredSignatureError:
        raise TokenExpiredError("Token expired") from None
    except jwt.PyJWTError:
        raise UnauthorizedException("Invalid token") from None

    try:
        jti = payload_typed["jti"]
        mode = payload_typed["mode"]
        subject_id = payload_typed["sub"]
        session_id = payload_typed["session_id"]
    except KeyError:
        raise UnauthorizedException("Invalid token structure") from None

    if mode not in {"access_token", "refresh_token"}:
        raise UnauthorizedException("Invalid token structure")

    # The order of the rotation script: the live jti first, then the marker. The
    # client is built with decode_responses, so a string arrives.
    live_jti = cast(
        str | None,
        await redis_client.get(realm.keys.session_key(mode, subject_id, session_id)),
    )
    if live_jti == jti:
        return payload_typed
    if live_jti is None or mode == "access_token":
        raise UnauthorizedException("Token invalidated or expired")

    if await is_replay_of_live_pair(
        subject_id, jti, live_jti, redis_client, realm=realm
    ):
        return payload_typed

    # A session that a logout or a wipe ended since the read above is not a
    # reuse.
    if not await invalidate_session(
        subject_id, session_id, redis_client, keys=realm.keys
    ):
        raise UnauthorizedException("Token invalidated or expired")
    raise RefreshTokenReuseError(
        REUSE_DETECTED_MESSAGE, subject_id=subject_id, session_id=session_id
    )


async def decode_logout_identity(
    token: str | None, redis_client: Redis, realm: AuthRealm
) -> SessionIdentity | None:
    """Identify the session a logout request asks to terminate, or None.

    An expired token is accepted, or the client would keep a session it can neither
    use nor clear. The jti must match the session's `latest_access` key: otherwise
    any access token ever leaked could end every session the subject holds today.
    """
    if not token:
        return None

    if token.lower().startswith("bearer "):
        token = token[7:].strip()

    try:
        payload = cast(JWTPayload, decode_token(token, realm.secret, verify_exp=False))
    except jwt.PyJWTError:
        return None

    try:
        subject_id = payload["sub"]
        session_id = payload["session_id"]
        mode = payload["mode"]
        jti = payload["jti"]
    except KeyError:
        return None

    if mode != "access_token":
        return None

    latest_jti = await redis_client.get(
        realm.keys.latest_access(subject_id, session_id)
    )
    if latest_jti != jti:
        return None

    return SessionIdentity(subject_id=subject_id, session_id=session_id)
