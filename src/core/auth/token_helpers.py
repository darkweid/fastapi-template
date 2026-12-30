from collections.abc import Awaitable
import json
from typing import NamedTuple, cast

from redis.asyncio import Redis

from loggers import get_logger
from src.core.auth.errors import RefreshTokenReuseError
from src.core.auth.realm import AuthRealm
from src.core.auth.redis_keys import AuthRedisKeyBuilder
from src.core.auth.redis_scripts import ROTATE_REFRESH_TOKEN_SCRIPT
from src.core.errors.exceptions import UnauthorizedException

logger = get_logger(__name__)

REUSE_DETECTED_MESSAGE = "Token reuse detected. Session invalidated."


async def invalidate_all_sessions(
    subject_id: str, redis_client: Redis, *, keys: AuthRedisKeyBuilder
) -> None:
    """The used:* markers stay until their TTL: with the refresh keys gone, a replayed
    token cannot rotate."""
    index_key = keys.sessions(subject_id)
    # The shared client decodes responses; the cast narrows redis-py's union
    # type.
    session_ids = cast(list[str], await redis_client.zrange(index_key, 0, -1))

    token_keys: list[str] = []
    for session_id in session_ids:
        token_keys.append(keys.access(subject_id, session_id))
        token_keys.append(keys.refresh(subject_id, session_id))
        token_keys.append(keys.latest_access(subject_id, session_id))

    if token_keys:
        await redis_client.delete(*token_keys)
    if session_ids:
        # ZREM what was read, never DEL of the index: a session registered while
        # this wipe runs must stay in it.
        await redis_client.zrem(index_key, *session_ids)


async def invalidate_session(
    subject_id: str,
    session_id: str,
    redis_client: Redis,
    *,
    keys: AuthRedisKeyBuilder,
) -> bool:
    """Drop one session's keys and its index entry; False when it had already ended.

    One transaction, so exactly one of several concurrent calls answers True. When
    the reply is lost none does, and a reuse detected there goes unrecorded.
    """
    async with redis_client.pipeline(transaction=True) as pipe:
        pipe.delete(
            keys.access(subject_id, session_id),
            keys.refresh(subject_id, session_id),
            keys.latest_access(subject_id, session_id),
        )
        pipe.zrem(keys.sessions(subject_id), session_id)
        deleted, _ = await pipe.execute()
    return bool(deleted)


class SessionPair(NamedTuple):
    """The jtis and unix timestamps of one access/refresh pair: with the subject and the
    session, enough to sign the same bytes again."""

    issued_at: int
    refresh_jti: str
    refresh_expires_at: int
    access_jti: str
    access_expires_at: int


class UsedMarker(NamedTuple):
    """What the rotation script stamped on a rotated-out refresh token."""

    rotated_at: int
    successor: SessionPair


def parse_used_marker(value: str) -> UsedMarker | None:
    """None for any other shape, which callers treat as reuse."""
    try:
        raw = json.loads(value)
        if not isinstance(raw, dict):
            return None
        refresh_jti = raw["refresh_jti"]
        access_jti = raw["access_jti"]
        if not isinstance(refresh_jti, str) or not isinstance(access_jti, str):
            return None
        return UsedMarker(
            rotated_at=int(raw["at"]),
            successor=SessionPair(
                issued_at=int(raw["issued_at"]),
                refresh_jti=refresh_jti,
                refresh_expires_at=int(raw["refresh_expires_at"]),
                access_jti=access_jti,
                access_expires_at=int(raw["access_expires_at"]),
            ),
        )
    except (KeyError, TypeError, ValueError):
        return None


async def is_replay_of_live_pair(
    subject_id: str,
    jti: str,
    live_refresh_jti: str,
    redis_client: Redis,
    *,
    realm: AuthRealm,
) -> bool:
    """Whether a rotated-out refresh token may still be answered with its pair: inside
    the grace window and while that pair is still the session's live one, so the
    client never received it.

    A pre-check of the rule the rotation script applies atomically.
    `live_refresh_jti` is read before this call: in the other order a rotation in
    between looks like a reuse.
    """
    stored = cast(str | None, await redis_client.get(realm.keys.used(subject_id, jti)))
    marker = parse_used_marker(stored) if stored is not None else None
    if marker is None or marker.successor.refresh_jti != live_refresh_jti:
        return False

    # The Redis clock also stamped the marker, so app hosts need no clock sync.
    seconds, _ = await redis_client.time()
    return int(seconds) - marker.rotated_at <= realm.reuse_grace_seconds()


async def execute_token_rotation(
    subject_id: str,
    session_id: str,
    jti: str,
    redis_client: Redis,
    *,
    realm: AuthRealm,
    successor: SessionPair,
) -> SessionPair:
    """Run the rotation script and answer the pair the session now holds: `successor` on
    'OK', the earlier pair on 'REPLAY' for the caller to sign again.

    Every other verdict raises 401 under one code. A reuse ends only the token's own
    session, or anyone holding an old token could sign the subject out everywhere.
    RefreshTokenReuseError is raised only by the call that ended the session.
    """

    keys = realm.keys
    result: str | list[str] = await cast(
        Awaitable[str | list[str]],
        redis_client.eval(
            ROTATE_REFRESH_TOKEN_SCRIPT,
            5,
            keys.refresh(subject_id, session_id),
            keys.used(subject_id, jti),
            keys.access(subject_id, session_id),
            keys.sessions(subject_id),
            keys.latest_access(subject_id, session_id),
            jti,
            str(realm.reuse_grace_seconds()),
            session_id,
            successor.refresh_jti,
            str(realm.refresh_ttl_minutes() * 60),
            successor.access_jti,
            str(realm.access_ttl_minutes() * 60),
            str(successor.refresh_expires_at),
            str(successor.access_expires_at),
            str(successor.issued_at),
        ),
    )

    if result == "OK":
        return successor
    if result == "INVALID":
        raise UnauthorizedException("Token invalidated or expired")

    if isinstance(result, list) and len(result) == 2 and result[0] == "REPLAY":
        marker = parse_used_marker(result[1])
        if marker is not None:
            # The one path that hands a live pair to the holder of its previous
            # refresh token: worth a trace.
            logger.info(
                "[RotateRefreshToken] Replayed rotation answered with its pair; "
                "subject=%s session=%s rotated_at=%s",
                subject_id,
                session_id,
                marker.rotated_at,
            )
            return marker.successor
        # A marker this code cannot read falls through to the reuse branch.

    # An unknown verdict ends the session too: nothing verified this token.
    if result != "REUSED":
        logger.error(
            "[RotateRefreshToken] Unrecognised rotation verdict %r; "
            "treating it as a reuse and ending the session",
            result,
        )

    ended = await invalidate_session(subject_id, session_id, redis_client, keys=keys)
    if not ended:
        raise UnauthorizedException("Token invalidated or expired")
    raise RefreshTokenReuseError(
        REUSE_DETECTED_MESSAGE, subject_id=subject_id, session_id=session_id
    )
