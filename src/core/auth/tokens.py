from typing import Any
from uuid import uuid4

import jwt
from redis.asyncio import Redis

from src.core.auth.jwt_payload_schema import JWTPayload
from src.core.auth.realm import AuthRealm
from src.core.auth.token_helpers import (
    SessionPair,
    execute_token_rotation,
)
from src.core.schemas import TokenModel
from src.core.utils.datetime_utils import get_utc_now
from src.main.config import config

# Verification refuses a token without them, so a token signed before a claim
# was introduced, or by hand without one, never authenticates.
REQUIRED_CLAIMS = ("exp", "iat", "iss", "aud", "sub")


def sign_token(
    *,
    sub: str,
    mode: str,
    jti: str,
    issued_at: int,
    expires_at: int,
    secret: str,
    session_id: str | None = None,
    extra_data: dict[str, Any] | None = None,
) -> str:
    """Sign one JWT from fixed claims; the same claims sign the same bytes."""
    payload: JWTPayload = {
        "sub": sub,
        "iat": issued_at,
        "exp": expires_at,
        "iss": config.jwt.JWT_ISSUER,
        "aud": config.jwt.JWT_AUDIENCE,
        "mode": mode,
        "jti": jti,
    }
    if session_id is not None:
        payload["session_id"] = session_id

    token_data: dict[str, Any] = {**(extra_data or {}), **payload}
    return str(jwt.encode(token_data, secret, config.jwt.ALGORITHM))


def decode_token(token: str, secret: str, *, verify_exp: bool = True) -> dict[str, Any]:
    """Verify a token's signature, issuer and audience and return its claims.

    Raises the PyJWT error of the first check that fails; `verify_exp=False`
    relaxes only the expiry, never the signature, issuer or audience.
    """
    return dict(
        jwt.decode(
            token,
            secret,
            algorithms=[config.jwt.ALGORITHM],
            audience=config.jwt.JWT_AUDIENCE,
            issuer=config.jwt.JWT_ISSUER,
            # `iat` is required but not compared with the clock: PyJWT refuses a
            # token issued "in the future" with no leeway, so a host whose clock
            # lags the issuer's by a second would refuse a fresh token. `exp`
            # bounds the lifetime on its own.
            options={
                "require": list(REQUIRED_CLAIMS),
                "verify_exp": verify_exp,
                "verify_iat": False,
            },
        )
    )


def now_seconds() -> int:
    return int(get_utc_now().timestamp())


def build_token(
    *,
    sub: str,
    mode: str,
    ttl_minutes: int,
    secret: str,
    session_id: str | None = None,
    extra_data: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """
    Sign one JWT and return it with its jti. Nothing is registered in Redis:
    the token is not live until a caller stores the jti.
    """
    jti = str(uuid4())
    issued_at = now_seconds()
    token = sign_token(
        sub=sub,
        mode=mode,
        jti=jti,
        issued_at=issued_at,
        expires_at=issued_at + ttl_minutes * 60,
        secret=secret,
        session_id=session_id,
        extra_data=extra_data,
    )
    return token, jti


async def _issue_session_token(
    *,
    realm: AuthRealm,
    sub: str,
    session_id: str,
    mode: str,
    ttl_minutes: int,
    redis_client: Redis,
) -> tuple[str, str]:
    """Sign one token of a session and make its jti the session's live one."""
    token, jti = build_token(
        sub=sub,
        mode=mode,
        ttl_minutes=ttl_minutes,
        secret=realm.secret,
        session_id=session_id,
    )
    await redis_client.set(
        realm.keys.session_key(mode, sub, session_id), jti, ex=ttl_minutes * 60
    )

    # Register the session in the per-user index so a wipe can find every
    # session without a keyspace SCAN. Members are scored by the moment
    # their refresh lifetime ends and stale ones are pruned here, on
    # issuance - nothing else removes a session whose refresh token
    # silently expired, so without the prune the index would only grow.
    # The index TTL always covers the refresh lifetime - the
    # longest-lived credential of any session.
    index_key = realm.keys.sessions(sub)
    index_ttl_seconds = realm.refresh_ttl_minutes() * 60
    redis_now_seconds, _ = await redis_client.time()
    await redis_client.zremrangebyscore(index_key, 0, int(redis_now_seconds))
    await redis_client.zadd(
        index_key, {session_id: int(redis_now_seconds) + index_ttl_seconds}
    )
    await redis_client.expire(index_key, index_ttl_seconds)

    return token, jti


async def create_access_token(
    data: dict[str, Any],
    redis_client: Redis,
    *,
    realm: AuthRealm,
    session_id: str | None = None,
) -> str:
    """
    Issue an access token and register its jti under the session's Redis key.

    `data` must carry `sub`, which the annotation cannot say. Omitting
    `session_id` does not mean the current session - it opens a new one, which
    is what login wants and what a refresh must never do.
    """
    if session_id is None:
        session_id = str(uuid4())

    token, jti = await _issue_session_token(
        realm=realm,
        sub=data["sub"],
        session_id=session_id,
        mode="access_token",
        ttl_minutes=realm.access_ttl_minutes(),
        redis_client=redis_client,
    )
    # As long as the session can live: logout still names it by this access
    # token after the token expires.
    await redis_client.set(
        realm.keys.latest_access(data["sub"], session_id),
        jti,
        ex=realm.refresh_ttl_minutes() * 60,
    )
    return token


async def create_refresh_token(
    data: dict[str, Any],
    redis_client: Redis,
    *,
    realm: AuthRealm,
    session_id: str | None = None,
) -> str:
    """
    Issue a refresh token and register its jti under the session's Redis key.

    Same contract as create_access_token: `sub` is required inside `data`, and
    an omitted `session_id` opens a new session rather than continuing one.
    """
    if session_id is None:
        session_id = str(uuid4())

    token, _ = await _issue_session_token(
        realm=realm,
        sub=data["sub"],
        session_id=session_id,
        mode="refresh_token",
        ttl_minutes=realm.refresh_ttl_minutes(),
        redis_client=redis_client,
    )
    return token


def sign_session_pair(
    subject_id: str, session_id: str, pair: SessionPair, *, realm: AuthRealm
) -> TokenModel:
    return TokenModel(
        access_token=sign_token(
            sub=subject_id,
            mode="access_token",
            jti=pair.access_jti,
            issued_at=pair.issued_at,
            expires_at=pair.access_expires_at,
            secret=realm.secret,
            session_id=session_id,
        ),
        refresh_token=sign_token(
            sub=subject_id,
            mode="refresh_token",
            jti=pair.refresh_jti,
            issued_at=pair.issued_at,
            expires_at=pair.refresh_expires_at,
            secret=realm.secret,
            session_id=session_id,
        ),
    )


async def rotate_session_tokens(
    old_payload: JWTPayload, redis_client: Redis, *, realm: AuthRealm
) -> TokenModel:
    """
    Burn the presented refresh token and hand out a new access/refresh pair for
    the same session.

    A client whose rotation went through but whose answer was lost presents the
    old token again: inside the grace window, while the refresh token it was
    exchanged for has not been rotated yet, it gets that same pair, byte for
    byte. Presenting a rotated-out token in any other case is theft until proven
    otherwise and ends the session, not just this request. `old_payload` comes
    from `verify_jti`, which has checked its claims. The pair keeps the old
    session id, so a client that refreshes does not appear as a new login.
    """

    subject_id = old_payload["sub"]
    session_id = old_payload["session_id"]
    issued_at = now_seconds()
    live_pair = await execute_token_rotation(
        subject_id,
        session_id,
        old_payload["jti"],
        redis_client,
        realm=realm,
        successor=SessionPair(
            issued_at=issued_at,
            refresh_jti=str(uuid4()),
            refresh_expires_at=issued_at + realm.refresh_ttl_minutes() * 60,
            access_jti=str(uuid4()),
            access_expires_at=issued_at + realm.access_ttl_minutes() * 60,
        ),
    )
    return sign_session_pair(subject_id, session_id, live_pair, realm=realm)
