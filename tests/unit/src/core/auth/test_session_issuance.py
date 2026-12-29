import pytest

from src.core.auth.session_issuance import LoginThrottle, issue_session_pair
from tests.fakes.redis import InMemoryRedis
from tests.helpers.realm import build_test_realm

REALM = build_test_realm("throttle")


@pytest.mark.asyncio
async def test_issue_session_pair_returns_an_access_and_refresh_token(
    fake_redis: InMemoryRedis,
) -> None:
    tokens = await issue_session_pair(
        realm=REALM, subject_id="42", claims={}, redis_client=fake_redis
    )

    assert tokens.access_token
    assert tokens.refresh_token


@pytest.mark.asyncio
async def test_issue_session_pair_reuses_one_session_id_for_both_tokens(
    fake_redis: InMemoryRedis,
) -> None:
    await issue_session_pair(
        realm=REALM,
        subject_id="42",
        claims={},
        redis_client=fake_redis,
        session_id="s1",
    )

    assert await fake_redis.get(REALM.keys.access("42", "s1")) is not None
    assert await fake_redis.get(REALM.keys.refresh("42", "s1")) is not None


@pytest.mark.asyncio
async def test_clear_removes_the_counter(fake_redis: InMemoryRedis) -> None:
    throttle = LoginThrottle(REALM, limit=3, window_seconds=60)
    key = REALM.keys.login_failures("a@example.com")
    await fake_redis.setex(key, 60, "2")

    await throttle.clear("a@example.com", fake_redis)

    assert await fake_redis.exists(key) == 0
