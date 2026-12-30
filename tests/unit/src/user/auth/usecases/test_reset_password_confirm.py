from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import jwt
import pytest

from src.core.schemas import SuccessResponse
from src.main.config import config
from src.user.auth.realm import (
    RESET_PASSWORD_PURPOSE,
    USER_AUTH_REALM,
)
from src.user.auth.schemas import (
    ResetPasswordModel,
)
from src.user.auth.usecases.reset_password_confirm import ResetPasswordConfirmUseCase
from src.user.cache_keys import user_cache_keys
from tests.factories.token_factory import (
    build_reset_password_token,
)
from tests.factories.user_factory import build_user
from tests.fakes.cache import InMemoryCache
from tests.fakes.db import FakeAsyncSession
from tests.fakes.redis import InMemoryRedis
from tests.fakes.users import FakeUsersRepository, users_uow


async def test_reset_password_confirm_success(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    invalidate_mock = AsyncMock()
    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_confirm.invalidate_all_sessions",
        invalidate_mock,
    )

    token = await build_reset_password_token(
        {"email": user.email},
        fake_redis,
    )
    cache_key = user_cache_keys.summary(user.id)
    await cache.set(cache_key, {"name": "stale"}, ttl=60)
    cache_invalidate_spy = AsyncMock(wraps=cache.invalidate)
    cache.invalidate = cache_invalidate_spy  # type: ignore[method-assign]
    # An attacker-filled login throttle must fall with the reset: the reset
    # proves mailbox ownership.
    login_failures_key = USER_AUTH_REALM.keys.login_failures(user.email)
    await fake_redis.setex(login_failures_key, 600, "25")

    use_case = ResetPasswordConfirmUseCase(uow, fake_redis, cache)
    result = await use_case.execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert result == SuccessResponse(success=True)
    invalidate_mock.assert_awaited_once()
    uow.commit.assert_awaited_once()
    uow.flush.assert_awaited_once()
    assert await cache.get(cache_key) is None
    # Pre-commit bump plus the after-commit hook's second bump.
    assert cache_invalidate_spy.await_count == 2
    assert (
        await fake_redis.exists(
            USER_AUTH_REALM.keys.one_time(RESET_PASSWORD_PURPOSE, user.email)
        )
        == 0
    )
    assert await fake_redis.exists(login_failures_key) == 0
    assert uow.published_codes == ["user.password_reset"]


async def test_a_reset_verifies_an_unverified_account(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    """Without it the reset succeeds and the new password still cannot sign in."""
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    token = await build_reset_password_token({"email": user.email}, fake_redis)

    result = await ResetPasswordConfirmUseCase(uow, fake_redis, cache).execute(
        ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert result == SuccessResponse(success=True)
    assert users_repo.update.await_args.args[1]["is_verified"] is True
    assert uow.published_codes == ["user.password_reset", "user.email_verified"]


async def test_reset_password_confirm_invalid_mode(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    users_repo = FakeUsersRepository(build_user())
    uow = users_uow(fake_session, users_repo)
    payload = {
        "email": "user@example.com",
        "mode": "other",
        "iat": int(datetime.now(UTC).timestamp()),
        "exp": int((datetime.now(UTC) + timedelta(hours=1)).timestamp()),
        "iss": config.jwt.JWT_ISSUER,
        "aud": config.jwt.JWT_AUDIENCE,
        "sub": "user@example.com",
        "identifier": "user@example.com",
    }
    token = jwt.encode(
        payload, config.jwt.JWT_USER_RESET_PASSWORD_SECRET_KEY, config.jwt.ALGORITHM
    )

    use_case = ResetPasswordConfirmUseCase(uow, fake_redis, cache)
    result = await use_case.execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert result == SuccessResponse(success=False)


async def test_reset_password_confirm_rejects_inactive_jti(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    token = await build_reset_password_token({"email": user.email}, fake_redis)
    await fake_redis.delete(
        USER_AUTH_REALM.keys.one_time(RESET_PASSWORD_PURPOSE, user.email)
    )

    use_case = ResetPasswordConfirmUseCase(uow, fake_redis, cache)
    result = await use_case.execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert result == SuccessResponse(success=False)
    uow.commit.assert_not_awaited()


async def test_reset_password_confirm_redis_failure_skips_commit(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    invalidate_mock = AsyncMock(side_effect=RuntimeError("redis down"))
    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_confirm.invalidate_all_sessions",
        invalidate_mock,
    )
    token = await build_reset_password_token({"email": user.email}, fake_redis)
    use_case = ResetPasswordConfirmUseCase(uow, fake_redis, cache)

    with pytest.raises(RuntimeError, match="redis down"):
        await use_case.execute(
            data=ResetPasswordModel(token=token, password="StrongPass1!")
        )

    uow.flush.assert_awaited_once()
    uow.commit.assert_not_awaited()
    uow.rollback.assert_awaited_once()
    assert (
        await fake_redis.exists(
            USER_AUTH_REALM.keys.one_time(RESET_PASSWORD_PURPOSE, user.email)
        )
        == 0
    )


async def test_reset_password_confirm_cannot_reuse_successful_token(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    invalidate_mock = AsyncMock()
    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_confirm.invalidate_all_sessions",
        invalidate_mock,
    )
    token = await build_reset_password_token({"email": user.email}, fake_redis)
    use_case = ResetPasswordConfirmUseCase(uow, fake_redis, cache)

    first_result = await use_case.execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )
    second_result = await use_case.execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert first_result == SuccessResponse(success=True)
    assert second_result == SuccessResponse(success=False)
    assert invalidate_mock.await_count == 1


async def test_reset_password_confirm_commit_failure_after_invalidation_consumes_token(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    uow.commit = AsyncMock(side_effect=RuntimeError("db down"))
    invalidate_mock = AsyncMock()
    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_confirm.invalidate_all_sessions",
        invalidate_mock,
    )
    token = await build_reset_password_token({"email": user.email}, fake_redis)
    use_case = ResetPasswordConfirmUseCase(uow, fake_redis, cache)

    with pytest.raises(RuntimeError, match="db down"):
        await use_case.execute(
            data=ResetPasswordModel(token=token, password="StrongPass1!")
        )

    assert (
        await fake_redis.exists(
            USER_AUTH_REALM.keys.one_time(RESET_PASSWORD_PURPOSE, user.email)
        )
        == 0
    )
    invalidate_mock.assert_awaited_once()
    uow.flush.assert_awaited_once()
    uow.rollback.assert_awaited_once()


async def test_reset_password_confirm_refuses_a_blocked_account(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    """Hashed first, or the fast refusal tells a blocked account apart. The link is
    spent, or every repeat would cost another hash."""
    user = build_user(is_active=False)
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    hashed = AsyncMock(return_value="hash")
    wipe = AsyncMock()
    module = "src.user.auth.usecases.reset_password_confirm"
    monkeypatch.setattr(f"{module}.hash_password", hashed)
    monkeypatch.setattr(f"{module}.invalidate_all_sessions", wipe)
    failures_key = USER_AUTH_REALM.keys.login_failures(user.email)
    await fake_redis.setex(failures_key, 600, "25")
    token = await build_reset_password_token({"email": user.email}, fake_redis)

    result = await ResetPasswordConfirmUseCase(uow, fake_redis, cache).execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert result == SuccessResponse(success=False)
    hashed.assert_awaited_once()
    users_repo.get_single.assert_awaited_once_with(
        fake_session, for_update=True, email=user.email
    )
    users_repo.update.assert_not_awaited()
    wipe.assert_not_awaited()
    assert await fake_redis.get(failures_key) == "25"
    assert not await fake_redis.exists(
        USER_AUTH_REALM.keys.one_time(RESET_PASSWORD_PURPOSE, user.email)
    )
    assert uow.published == []


async def test_a_reset_link_superseded_while_hashing_changes_nothing(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    """The link was live when it was read; only spending it decides."""
    user = build_user()
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    claims = {"email": user.email}
    link_key = USER_AUTH_REALM.keys.one_time(RESET_PASSWORD_PURPOSE, user.email)
    sends_key = USER_AUTH_REALM.keys.link_sends(RESET_PASSWORD_PURPOSE, user.email)
    failures_key = USER_AUTH_REALM.keys.login_failures(user.email)
    await fake_redis.setex(sends_key, 600, "1")
    await fake_redis.setex(failures_key, 600, "25")
    token = await build_reset_password_token(claims, fake_redis)
    newer: list[str | None] = []

    async def hash_beside_a_new_request(_: str) -> str:
        await build_reset_password_token(claims, fake_redis)
        newer.append(await fake_redis.get(link_key))
        return "hash"

    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_confirm.hash_password",
        hash_beside_a_new_request,
    )

    result = await ResetPasswordConfirmUseCase(uow, fake_redis, cache).execute(
        ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert result == SuccessResponse(success=False)
    users_repo.update.assert_not_awaited()
    assert uow.published == []
    assert [await fake_redis.get(link_key)] == newer
    assert await fake_redis.get(sends_key) == "1"
    assert await fake_redis.get(failures_key) == "25"
