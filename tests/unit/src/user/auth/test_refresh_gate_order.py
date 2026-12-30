"""The order of the refresh route's gates against the real rate limiter.

Other refresh tests replace `RateLimiter.__call__`, and with it the identifier,
which reads the refresh cookie. Run before the CSRF check, it would let a forged
request burn the victim's slots or trigger reuse detection before the 403.
"""

from collections.abc import AsyncGenerator
from unittest.mock import AsyncMock

from fastapi import FastAPI
import pytest
import pytest_asyncio

from src.core.auth.cookies import CSRF_HEADER_NAME
from src.core.auth.csrf import build_csrf_token
from src.core.database.session import get_session
from src.core.limiter import FastAPILimiter
from src.core.redis.dependencies import get_redis_client
from src.core.schemas import TokenModel
from src.main.config import get_settings
from src.user.auth.realm import USER_AUTH_REALM
from src.user.auth.usecases.refresh_access import get_refresh_access_use_case
from src.user.repositories import UserRepository
from tests.factories.token_factory import build_refresh_token
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession
from tests.fakes.redis import InMemoryRedis
from tests.helpers.overrides import DependencyOverrides
from tests.helpers.providers import ProvideAsyncValue, ProvideValue

REFRESH_COOKIE_NAME = USER_AUTH_REALM.refresh_cookie
REFRESH_COOKIE_PATH = USER_AUTH_REALM.refresh_cookie_path
SESSION_ID = "session-under-test"


class FakeUseCase:
    def __init__(self, result: TokenModel) -> None:
        self.execute = AsyncMock(return_value=result)


@pytest_asyncio.fixture
async def live_limiter(
    app: FastAPI, fake_redis: InMemoryRedis
) -> AsyncGenerator[InMemoryRedis]:
    """The real limiter on the fake redis. `app.state.redis_client` is set too: the
    identifier reads it past DI."""
    previous_redis = FastAPILimiter.redis
    previous_sha = FastAPILimiter.lua_sha
    previous_state_client = getattr(app.state, "redis_client", None)
    FastAPILimiter.redis = fake_redis
    FastAPILimiter.lua_sha = await fake_redis.script_load(FastAPILimiter.lua_script)
    app.state.redis_client = fake_redis
    yield fake_redis
    FastAPILimiter.redis = previous_redis
    FastAPILimiter.lua_sha = previous_sha
    app.state.redis_client = previous_state_client


def _limiter_keys(fake_redis: InMemoryRedis) -> list[str]:
    prefix = f"{FastAPILimiter.prefix}:"
    return [key for key in fake_redis.evalsha_keys if key.startswith(prefix)]


@pytest.mark.asyncio
async def test_csrf_failure_does_not_consume_the_session_rate_limit(
    async_client,
    dependency_overrides: DependencyOverrides,
    live_limiter: InMemoryRedis,
    fake_session: FakeAsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = build_user()
    refresh_token = await build_refresh_token(
        {"sub": str(user.id)}, live_limiter, session_id=SESSION_ID
    )

    dependency_overrides.set(get_redis_client, ProvideValue(live_limiter))
    dependency_overrides.set(get_session, ProvideAsyncValue(fake_session))
    monkeypatch.setattr(UserRepository, "get_single", AsyncMock(return_value=user))
    dependency_overrides.set(
        get_refresh_access_use_case,
        ProvideValue(FakeUseCase(TokenModel(access_token="a", refresh_token="r"))),
    )

    async_client.cookies.set(
        REFRESH_COOKIE_NAME, refresh_token, path=REFRESH_COOKIE_PATH
    )
    live_limiter.evalsha_keys.clear()

    response = await async_client.post("/v1/users/auth/login/refresh")

    assert response.status_code == 403
    assert response.json()["message"] == "CSRF validation failed"

    keys = _limiter_keys(live_limiter)
    # The IP-scoped limiter stands in front of the CSRF gate, so its key proves
    # the limiter is live here.
    assert keys, "The rate limiter never ran - this test would pass vacuously"
    assert not any(
        SESSION_ID in key for key in keys
    ), f"The session-scoped limiter ran before the CSRF gate: {keys}"


@pytest.mark.asyncio
async def test_valid_csrf_consumes_the_rate_limit_of_its_session_alone(
    async_client,
    dependency_overrides: DependencyOverrides,
    live_limiter: InMemoryRedis,
    fake_session: FakeAsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate order must not disable the limit for genuine traffic, and a
    second device of the same user must not share its budget."""
    user = build_user()
    refresh_token = await build_refresh_token(
        {"sub": str(user.id)}, live_limiter, session_id=SESSION_ID
    )
    tokens = TokenModel(access_token="access-2", refresh_token="refresh-2")

    dependency_overrides.set(get_redis_client, ProvideValue(live_limiter))
    dependency_overrides.set(get_session, ProvideAsyncValue(fake_session))
    monkeypatch.setattr(UserRepository, "get_single", AsyncMock(return_value=user))
    dependency_overrides.set(
        get_refresh_access_use_case, ProvideValue(FakeUseCase(tokens))
    )

    async_client.cookies.set(
        REFRESH_COOKIE_NAME, refresh_token, path=REFRESH_COOKIE_PATH
    )
    live_limiter.evalsha_keys.clear()

    response = await async_client.post(
        "/v1/users/auth/login/refresh",
        headers={
            CSRF_HEADER_NAME: build_csrf_token(
                refresh_token, get_settings().cookie.CSRF_SECRET_KEY
            )
        },
    )

    assert response.status_code == 200
    keys = _limiter_keys(live_limiter)
    assert any(
        SESSION_ID in key for key in keys
    ), f"The session-scoped limiter never ran for a legitimate request: {keys}"
    assert not any(str(user.id) in key for key in keys)
