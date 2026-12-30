from fastapi import Response
import pytest

from src.core.auth.cookies import TokenCookieResponder
from src.core.auth.realm import AuthRealm
from src.core.auth.session_issuance import issue_session_pair
from src.core.auth.token_transport import TokenTransport
from src.core.auth.tokens import decode_token, rotate_session_tokens
from src.core.errors.exceptions import UnauthorizedException
from src.main.config import config
from tests.fakes.redis import InMemoryRedis
from tests.helpers.realm import build_test_realm


@pytest.mark.parametrize(
    ("access", "refresh"), [(61, 60), (0, 60), (-1, 60), (0, 0), (-2, -1)]
)
def test_lifetimes_no_session_can_live_with_are_rejected(
    access: int, refresh: int
) -> None:
    """The session index expires with the refresh lifetime; a longer access
    lifetime would leave access keys no session wipe can find. Redis refuses an
    expiry of 0 or less, so every sign-in of such a realm would fail."""
    with pytest.raises(ValueError, match="'staff'.*must be positive and not exceed"):
        build_test_realm(
            "staff", access_ttl_minutes=access, refresh_ttl_minutes=refresh
        )


def test_an_access_token_as_long_as_the_refresh_token_is_accepted() -> None:
    realm = build_test_realm("staff", access_ttl_minutes=60, refresh_ttl_minutes=60)

    assert realm.access_ttl_minutes() == 60


async def _assert_lifetimes(
    redis_client: InMemoryRedis, realm: AuthRealm, access_token: str
) -> None:
    claims = decode_token(access_token, realm.secret)
    assert claims["exp"] - claims["iat"] == 2 * 60
    keys = realm.keys
    assert await redis_client.ttl(keys.access("1", "s1")) == 2 * 60
    for key in (
        keys.refresh("1", "s1"),
        keys.latest_access("1", "s1"),
        keys.sessions("1"),
    ):
        assert await redis_client.ttl(key) == 7 * 60


async def test_each_realm_issues_and_rotates_with_its_own_lifetimes(
    fake_redis: InMemoryRedis,
) -> None:
    """A staff realm wants shorter sessions than the users'; a lifetime read from
    the users' settings anywhere on the way would undo that."""
    realm = build_test_realm(
        "staff", access_ttl_minutes=2, refresh_ttl_minutes=7, reuse_grace_seconds=0
    )
    pair = await issue_session_pair(
        realm=realm, subject_id="1", redis_client=fake_redis, session_id="s1"
    )
    await _assert_lifetimes(fake_redis, realm, pair.access_token)

    response = Response()
    TokenCookieResponder(realm, config.cookie).apply(
        pair, response, TokenTransport.COOKIE
    )
    for cookie in response.headers.getlist("set-cookie"):
        assert "Max-Age=420" in cookie

    old = decode_token(pair.refresh_token, realm.secret)
    assert old["exp"] - old["iat"] == 7 * 60
    rotated = await rotate_session_tokens(old, fake_redis, realm=realm)

    await _assert_lifetimes(fake_redis, realm, rotated.access_token)
    with pytest.raises(UnauthorizedException, match="reuse detected"):
        await rotate_session_tokens(old, fake_redis, realm=realm)
