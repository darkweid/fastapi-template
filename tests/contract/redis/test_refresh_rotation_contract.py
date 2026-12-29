import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
import json
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from redis.asyncio import Redis

from src.core.auth.credentials import verify_jti
from src.core.auth.errors import RefreshTokenReuseError
from src.core.auth.jwt_payload_schema import JWTPayload
from src.core.auth.session_issuance import issue_session_pair
from src.core.auth.token_helpers import invalidate_all_sessions, invalidate_session
import src.core.auth.tokens as tokens
from src.core.auth.tokens import rotate_session_tokens
from src.core.errors.exceptions import UnauthorizedException
from src.core.schemas import TokenModel
from src.core.utils.datetime_utils import get_utc_now
from src.main.config import config
from src.user.auth.realm import USER_AUTH_REALM

KEYS = USER_AUTH_REALM.keys
AGED_SECONDS = 20


def _claims(token: str | None) -> dict[str, Any]:
    assert token is not None
    decoded: dict[str, Any] = jwt.decode(token, options={"verify_signature": False})
    return decoded


async def _login(redis_client: Redis, subject_id: str) -> JWTPayload:
    pair = await issue_session_pair(
        realm=USER_AUTH_REALM,
        subject_id=subject_id,
        claims={},
        redis_client=redis_client,
    )
    return cast(JWTPayload, _claims(pair.refresh_token))


def _session_keys(subject_id: str, session_id: str) -> list[str]:
    return [
        KEYS.access(subject_id, session_id),
        KEYS.refresh(subject_id, session_id),
        KEYS.latest_access(subject_id, session_id),
    ]


async def test_rotation_registers_the_new_pair_as_the_live_session(
    redis_backend: Redis,
) -> None:
    """Logout and the next refresh trust exactly these keys; a pair the script
    did not register is a session the user cannot use or end."""
    subject_id = str(uuid4())
    old = await _login(redis_backend, subject_id)
    session_id = old["session_id"]

    rotated = await rotate_session_tokens(old, redis_backend, realm=USER_AUTH_REALM)

    new_refresh = _claims(rotated.refresh_token)
    new_access = _claims(rotated.access_token)
    assert (
        await redis_backend.get(KEYS.refresh(subject_id, session_id))
        == new_refresh["jti"]
    )
    assert (
        await redis_backend.get(KEYS.access(subject_id, session_id))
        == new_access["jti"]
    )
    assert (
        await redis_backend.get(KEYS.latest_access(subject_id, session_id))
        == new_access["jti"]
    )
    now_seconds, _ = await redis_backend.time()
    score = await redis_backend.zscore(KEYS.sessions(subject_id), session_id)
    assert score is not None and score > now_seconds
    refresh_ttl = await redis_backend.ttl(KEYS.refresh(subject_id, session_id))
    assert 0 < refresh_ttl <= config.jwt.REFRESH_TOKEN_EXPIRE_MINUTES * 60


async def test_second_use_inside_the_grace_window_gets_the_same_pair(
    redis_backend: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A client whose refresh answer was lost retries with the token it still
    holds; it must get the pair it missed, and no second pair may go live."""
    monkeypatch.setattr(config.jwt, "REFRESH_TOKEN_REUSE_GRACE_SECONDS", 30)
    subject_id = str(uuid4())
    old = await _login(redis_backend, subject_id)
    rotated = await rotate_session_tokens(old, redis_backend, realm=USER_AUTH_REALM)
    keys = [
        *_session_keys(subject_id, old["session_id"]),
        KEYS.sessions(subject_id),
        KEYS.used(subject_id, old["jti"]),
    ]
    for key in keys:
        await redis_backend.expire(key, AGED_SECONDS)
    # A retry a second or more later must still get the pair signed at rotation.
    later = get_utc_now() + timedelta(seconds=5)
    monkeypatch.setattr(tokens, "get_utc_now", lambda: later)

    replayed = await rotate_session_tokens(old, redis_backend, realm=USER_AUTH_REALM)

    assert replayed == rotated
    assert (
        await redis_backend.get(KEYS.refresh(subject_id, old["session_id"]))
        == _claims(rotated.refresh_token)["jti"]
    )
    assert (
        await redis_backend.get(KEYS.access(subject_id, old["session_id"]))
        == _claims(rotated.access_token)["jti"]
    )
    # A replay that renewed anything would stretch the window or the session.
    for key in keys:
        assert 0 < await redis_backend.ttl(key) <= AGED_SECONDS, key


async def test_second_use_after_the_pair_was_used_is_reuse(
    redis_backend: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.jwt, "REFRESH_TOKEN_REUSE_GRACE_SECONDS", 30)
    subject_id = str(uuid4())
    old = await _login(redis_backend, subject_id)
    rotated = await rotate_session_tokens(old, redis_backend, realm=USER_AUTH_REALM)
    await rotate_session_tokens(
        cast(JWTPayload, _claims(rotated.refresh_token)),
        redis_backend,
        realm=USER_AUTH_REALM,
    )

    with pytest.raises(UnauthorizedException, match="reuse detected"):
        await rotate_session_tokens(old, redis_backend, realm=USER_AUTH_REALM)

    assert (
        await redis_backend.exists(*_session_keys(subject_id, old["session_id"])) == 0
    )


async def test_reuse_without_a_grace_window_ends_only_that_session(
    redis_backend: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rotated-out token presented again means it leaked, but it reaches only
    its own session: the subject's other sessions stay signed in."""
    monkeypatch.setattr(config.jwt, "REFRESH_TOKEN_REUSE_GRACE_SECONDS", 0)
    subject_id = str(uuid4())
    first = await _login(redis_backend, subject_id)
    second = await _login(redis_backend, subject_id)
    await rotate_session_tokens(first, redis_backend, realm=USER_AUTH_REALM)
    assert await redis_backend.exists(KEYS.used(subject_id, first["jti"])) == 0

    with pytest.raises(UnauthorizedException, match="reuse detected"):
        await rotate_session_tokens(first, redis_backend, realm=USER_AUTH_REALM)

    assert (
        await redis_backend.exists(*_session_keys(subject_id, first["session_id"])) == 0
    )
    assert (
        await redis_backend.exists(*_session_keys(subject_id, second["session_id"]))
        == 3
    )
    assert await redis_backend.zrange(KEYS.sessions(subject_id), 0, -1) == [
        second["session_id"]
    ]


@pytest.mark.parametrize(
    "used_marker",
    [
        pytest.param(
            lambda now, live_jti: json.dumps(
                {
                    "at": now - 60,
                    "refresh_jti": live_jti,
                    "refresh_expires_at": now + 600,
                    "access_jti": "a",
                    "access_expires_at": now + 60,
                    "issued_at": now - 60,
                }
            ),
            id="stale",
        ),
        pytest.param(lambda now, live_jti: str(now), id="no-pair"),
        pytest.param(lambda now, live_jti: "not-a-marker", id="unreadable"),
    ],
)
async def test_a_marker_outside_the_grace_window_is_reuse(
    redis_backend: Redis,
    monkeypatch: pytest.MonkeyPatch,
    used_marker: Callable[[int, str], str],
) -> None:
    """The grace window forgives a lost answer, not a replay a minute later; and
    a marker that names no readable pair must not be forgiven by default."""
    monkeypatch.setattr(config.jwt, "REFRESH_TOKEN_REUSE_GRACE_SECONDS", 30)
    subject_id = str(uuid4())
    first = await _login(redis_backend, subject_id)
    rotated = await rotate_session_tokens(first, redis_backend, realm=USER_AUTH_REALM)
    now_seconds, _ = await redis_backend.time()
    await redis_backend.set(
        KEYS.used(subject_id, first["jti"]),
        used_marker(int(now_seconds), _claims(rotated.refresh_token)["jti"]),
    )

    with pytest.raises(UnauthorizedException, match="reuse detected"):
        await rotate_session_tokens(first, redis_backend, realm=USER_AUTH_REALM)

    assert (
        await redis_backend.exists(*_session_keys(subject_id, first["session_id"])) == 0
    )


async def test_rotation_prunes_lapsed_sessions_from_the_index(
    redis_backend: Redis,
) -> None:
    """Nothing else removes a session whose refresh token silently expired; an
    index that only grows makes every session wipe slower."""
    subject_id = str(uuid4())
    old = await _login(redis_backend, subject_id)
    now_seconds, _ = await redis_backend.time()
    lapsed_session_id = str(uuid4())
    await redis_backend.zadd(
        KEYS.sessions(subject_id), {lapsed_session_id: int(now_seconds) - 1}
    )

    await rotate_session_tokens(old, redis_backend, realm=USER_AUTH_REALM)

    assert await redis_backend.zrange(KEYS.sessions(subject_id), 0, -1) == [
        old["session_id"]
    ]


async def test_a_rotation_renews_every_lifetime_of_the_session(
    redis_backend: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wipe finds sessions through the index, so the index and the session's
    score in it must last as long as its longest key. Logout names the session
    by its newest access token, expired or not. A used marker has no use past
    the grace window, and `noeviction` would keep each one."""
    monkeypatch.setattr(config.jwt, "REFRESH_TOKEN_REUSE_GRACE_SECONDS", 30)
    access_seconds = config.jwt.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    refresh_seconds = config.jwt.REFRESH_TOKEN_EXPIRE_MINUTES * 60
    subject_id = str(uuid4())
    old = await _login(redis_backend, subject_id)
    session_id = old["session_id"]
    index_key = KEYS.sessions(subject_id)
    # The login set the same lifetimes: aged, they show what the rotation renews.
    for key in [*_session_keys(subject_id, session_id), index_key]:
        await redis_backend.expire(key, AGED_SECONDS)
    rotated_at, _ = await redis_backend.time()
    await redis_backend.zadd(index_key, {session_id: rotated_at + AGED_SECONDS})

    await rotate_session_tokens(old, redis_backend, realm=USER_AUTH_REALM)

    lifetimes = {
        KEYS.access(subject_id, session_id): access_seconds,
        KEYS.refresh(subject_id, session_id): refresh_seconds,
        KEYS.latest_access(subject_id, session_id): refresh_seconds,
        index_key: refresh_seconds,
        KEYS.used(subject_id, old["jti"]): 30,
    }
    for key, seconds in lifetimes.items():
        assert seconds - 10 < await redis_backend.ttl(key) <= seconds, key
    score = await redis_backend.zscore(index_key, session_id)
    assert score is not None
    assert 0 <= score - (rotated_at + refresh_seconds) < 10


async def _live(redis_client: Redis, old: JWTPayload) -> None:
    pass


async def _just_rotated(redis_client: Redis, old: JWTPayload) -> None:
    await rotate_session_tokens(old, redis_client, realm=USER_AUTH_REALM)


async def _successor_rotated(redis_client: Redis, old: JWTPayload) -> None:
    first = await rotate_session_tokens(old, redis_client, realm=USER_AUTH_REALM)
    await rotate_session_tokens(
        cast(JWTPayload, _claims(first.refresh_token)),
        redis_client,
        realm=USER_AUTH_REALM,
    )


async def _window_over(redis_client: Redis, old: JWTPayload) -> None:
    await _just_rotated(redis_client, old)
    await redis_client.delete(KEYS.used(old["sub"], old["jti"]))


async def _wiped_inside_the_window(redis_client: Redis, old: JWTPayload) -> None:
    await _just_rotated(redis_client, old)
    await invalidate_all_sessions(old["sub"], redis_client, keys=KEYS)


async def _expired(redis_client: Redis, old: JWTPayload) -> None:
    await redis_client.delete(KEYS.refresh(old["sub"], old["session_id"]))


@pytest.mark.parametrize("entry", ["verify_jti", "rotation"])
@pytest.mark.parametrize(
    ("arrange", "refusal"),
    [
        (_live, None),
        (_just_rotated, None),
        (_successor_rotated, RefreshTokenReuseError),
        (_window_over, RefreshTokenReuseError),
        (_wiped_inside_the_window, UnauthorizedException),
        (_expired, UnauthorizedException),
    ],
)
async def test_the_pre_check_and_the_rotation_judge_a_token_alike(
    redis_backend: Redis,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    arrange: Callable[[Redis, JWTPayload], Awaitable[None]],
    refusal: type[UnauthorizedException] | None,
) -> None:
    """A token `verify_jti` refuses never reaches the rotation, and a reuse
    named for a session that already ended would record a theft nobody saw."""
    monkeypatch.setattr(config.jwt, "REFRESH_TOKEN_REUSE_GRACE_SECONDS", 30)
    old = await _login(redis_backend, str(uuid4()))
    await arrange(redis_backend, old)
    # A verdict of reuse would name the session whether or not it was still there.
    ended = AsyncMock(return_value=True)
    monkeypatch.setattr("src.core.auth.token_helpers.invalidate_session", ended)
    monkeypatch.setattr("src.core.auth.credentials.invalidate_session", ended)

    judge = (
        verify_jti(
            jwt.encode(dict(old), USER_AUTH_REALM.secret, config.jwt.ALGORITHM),
            redis_backend,
            USER_AUTH_REALM,
        )
        if entry == "verify_jti"
        else rotate_session_tokens(old, redis_backend, realm=USER_AUTH_REALM)
    )
    if refusal is None:
        await judge
        return
    with pytest.raises(UnauthorizedException) as caught:
        await judge
    assert type(caught.value) is refusal


async def test_concurrent_rotations_of_one_token_register_exactly_one_pair(
    real_redis: Redis,
    redis_client_factory: Callable[[], Redis],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two tabs refreshing at once must not register two live pairs - that is
    the race the rotation script exists to close; the ones that lose it are
    answered with the pair the winner registered."""
    monkeypatch.setattr(config.jwt, "REFRESH_TOKEN_REUSE_GRACE_SECONDS", 30)
    subject_id = str(uuid4())
    old = await _login(real_redis, subject_id)

    results = await asyncio.gather(
        *(
            rotate_session_tokens(old, redis_client_factory(), realm=USER_AUTH_REALM)
            for _ in range(8)
        ),
        return_exceptions=True,
    )

    assert all(isinstance(result, TokenModel) for result in results)
    pairs = {cast(TokenModel, result).refresh_token for result in results}
    assert len(pairs) == 1
    assert (
        await real_redis.get(KEYS.refresh(subject_id, old["session_id"]))
        == _claims(cast(TokenModel, results[0]).refresh_token)["jti"]
    )


async def test_one_of_several_reuses_names_the_session_it_ended(
    real_redis: Redis,
    redis_client_factory: Callable[[], Redis],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each named reuse becomes one audit row, so a burst of replays of one
    stolen token must name it once."""
    monkeypatch.setattr(config.jwt, "REFRESH_TOKEN_REUSE_GRACE_SECONDS", 0)
    old = await _login(real_redis, str(uuid4()))
    await rotate_session_tokens(old, real_redis, realm=USER_AUTH_REALM)

    results = await asyncio.gather(
        *(
            rotate_session_tokens(old, redis_client_factory(), realm=USER_AUTH_REALM)
            for _ in range(8)
        ),
        return_exceptions=True,
    )

    assert all(isinstance(result, UnauthorizedException) for result in results)
    named = [r for r in results if isinstance(r, RefreshTokenReuseError)]
    assert [error.session_id for error in named] == [old["session_id"]]


async def test_one_session_is_ended_once_and_leaves_the_index(
    redis_backend: Redis,
) -> None:
    subject_id = str(uuid4())
    ended = (await _login(redis_backend, subject_id))["session_id"]
    kept = (await _login(redis_backend, subject_id))["session_id"]

    assert await invalidate_session(subject_id, ended, redis_backend, keys=KEYS)
    assert not await invalidate_session(subject_id, ended, redis_backend, keys=KEYS)

    assert await redis_backend.exists(*_session_keys(subject_id, ended)) == 0
    assert await redis_backend.exists(KEYS.refresh(subject_id, kept)) == 1
    assert await redis_backend.zrange(KEYS.sessions(subject_id), 0, -1) == [kept]
