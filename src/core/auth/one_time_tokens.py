from contextlib import suppress
from typing import Any, NamedTuple

from redis.asyncio import Redis

from src.core.auth.challenges import INVALID_CHALLENGE_MESSAGE, ActiveChallengeRegistry
from src.core.auth.errors import ChallengeAlreadyLiveError
from src.core.auth.realm import AuthRealm
from src.core.auth.tokens import build_token, decode_token
from src.core.errors.exceptions import UnauthorizedException

IDENTIFIER_CLAIM = "identifier"


class IssuedOneTimeToken(NamedTuple):
    """`jti` is the stored challenge value: what `ActiveChallengeRegistry.retire`
    needs to take back this token and no newer one."""

    token: str
    jti: str


async def issue_one_time_token(
    *,
    realm: AuthRealm,
    purpose: str,
    identifier: str,
    mode: str,
    ttl_minutes: int,
    redis_client: Redis,
    extra_data: dict[str, Any] | None = None,
    only_if_absent: bool = False,
) -> IssuedOneTimeToken:
    """
    Mint a single-use token and make it the realm's live challenge for its purpose.

    The identifier arrives normalized: the core cannot know whether it is an
    email, a phone number or a login, so it neither lowercases nor validates it.

    With `only_if_absent` a live challenge is kept and ChallengeAlreadyLiveError
    raised: a repeated attempt must not retire what a newer request issued.

    A store that fails is taken back by its jti before the error leaves: Redis
    may have applied it and lost the reply. With Redis still unreachable the
    challenge stays live until its TTL, behind a token nobody holds.
    """
    token, jti = build_token(
        sub=identifier,
        mode=mode,
        ttl_minutes=ttl_minutes,
        secret=realm.one_time_secret(purpose),
        extra_data={**(extra_data or {}), IDENTIFIER_CLAIM: identifier},
    )

    registry = ActiveChallengeRegistry(realm)
    try:
        stored = await registry.store(
            purpose,
            identifier,
            jti,
            ttl_minutes * 60,
            redis_client,
            only_if_absent=only_if_absent,
        )
    except Exception:
        with suppress(Exception):
            await registry.retire(purpose, identifier, jti, redis_client)
        raise
    if not stored:
        raise ChallengeAlreadyLiveError("A newer token is already live.")
    return IssuedOneTimeToken(token, jti)


class LiveOneTimeToken(NamedTuple):
    """`jti` is what `ActiveChallengeRegistry.consume` needs to spend it."""

    identifier: str
    jti: str


def _read_claims(
    token: str, *, realm: AuthRealm, purpose: str, expected_mode: str | None
) -> LiveOneTimeToken:
    payload = decode_token(token, realm.one_time_secret(purpose))

    if expected_mode is not None and payload.get("mode") != expected_mode:
        raise UnauthorizedException(INVALID_CHALLENGE_MESSAGE)

    identifier, jti = payload.get(IDENTIFIER_CLAIM), payload.get("jti")
    if not identifier or not jti:
        raise UnauthorizedException(INVALID_CHALLENGE_MESSAGE)
    return LiveOneTimeToken(str(identifier), str(jti))


async def read_one_time_token(
    token: str,
    *,
    realm: AuthRealm,
    purpose: str,
    redis_client: Redis,
    expected_mode: str | None = None,
) -> LiveOneTimeToken:
    """
    Decode a single-use token that is live now, without spending it.

    For a flow that checks something else first and must leave the link usable
    when that fails. It raises what `decode_one_time_token` raises. Concurrent
    callers all pass here, so the flow acts only after
    `ActiveChallengeRegistry.consume` has accepted the jti.
    """
    live = _read_claims(
        token, realm=realm, purpose=purpose, expected_mode=expected_mode
    )
    if not await ActiveChallengeRegistry(realm).is_live(
        purpose, live.identifier, live.jti, redis_client
    ):
        raise UnauthorizedException(INVALID_CHALLENGE_MESSAGE)
    return live


async def decode_one_time_token(
    token: str,
    *,
    realm: AuthRealm,
    purpose: str,
    redis_client: Redis,
    expected_mode: str | None = None,
) -> str:
    """
    Decode a single-use token and consume the challenge behind it.

    A successful return spends the token: the challenge is gone before the
    caller does any work, so a caller whose own work then fails must let the
    holder ask for a new token rather than expect this one to decode again.
    That is what the single-use guarantee costs - checking the challenge
    without taking it lets two concurrent requests through on one token.
    The count of links mailed to the identifier goes with the challenge, so
    that request is mailed at once.

    Callers keep their own jwt.ExpiredSignatureError / jwt.InvalidTokenError
    ladders: this raises only for what can be decided after a successful
    decode - a missing identifier, a mode mismatch, or a challenge that is
    superseded, spent, or claimed by a concurrent caller first.
    """
    identifier, jti = _read_claims(
        token, realm=realm, purpose=purpose, expected_mode=expected_mode
    )
    await ActiveChallengeRegistry(realm).consume(
        purpose,
        identifier,
        jti,
        redis_client,
        also_delete=realm.keys.link_sends(purpose, identifier),
    )
    return identifier
