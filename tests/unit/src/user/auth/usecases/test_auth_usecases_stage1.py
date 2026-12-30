import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import jwt
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from src.core.auth.send_throttle import ThrottleSlot
from src.core.cache.memory_cache import InMemoryCache
from src.core.errors.exceptions import InstanceProcessingException
from src.core.schemas import SuccessResponse
from src.core.utils.datetime_utils import get_utc_now
from src.event_log.enums import ActorType
from src.main.config import config
from src.user.auth.realm import (
    RESET_PASSWORD_PURPOSE,
    USER_AUTH_REALM,
    VERIFICATION_PURPOSE,
)
from src.user.auth.schemas import (
    CreateUserModel,
    ResendVerificationModel,
    ResetPasswordModel,
    SendResetPasswordRequestModel,
)
from src.user.auth.usecases import register as register_module
from src.user.auth.usecases.register import RegisterUseCase
from src.user.auth.usecases.resend_verification import SendVerificationUseCase
from src.user.auth.usecases.reset_password_confirm import ResetPasswordConfirmUseCase
from src.user.auth.usecases.reset_password_request import ResetPasswordRequestUseCase
from src.user.auth.usecases.verify_email import VerifyEmailUseCase
from src.user.cache_keys import user_cache_keys
from src.user.models import User
from src.user.schemas import UserProfileViewModel
from tests.factories.token_factory import (
    build_reset_password_token,
    build_verification_token,
)
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession, FakeUnitOfWork
from tests.fakes.redis import InMemoryRedis
from tests.helpers.logs import capture_logger
from tests.helpers.providers import ProvideValue


class FakeUsersRepository:
    def __init__(
        self,
        user: User | None = None,
        updated_user: User | None = None,
    ) -> None:
        self._user = user
        self._updated_user = updated_user or user
        self.create = AsyncMock(side_effect=self._create)
        self.get_single = AsyncMock(side_effect=self._get_single)
        self.update = AsyncMock(side_effect=self._update)

    async def _create(self, session: FakeAsyncSession, data: dict) -> User:
        if self._user:
            return self._user
        return build_user(
            email=data["email"],
            username=data["username"],
            first_name=data["first_name"],
            last_name=data["last_name"],
            phone_number=data["phone_number"],
            password=data.get("password", "StrongPass1!"),
        )

    async def _get_single(
        self, session: FakeAsyncSession, **filters: object
    ) -> User | None:
        return self._user

    async def _update(
        self, session: FakeAsyncSession, data: dict, **filters: object
    ) -> User | None:
        return self._updated_user


SLOT = ThrottleSlot("throttle:key", "owner")


class FakeEmailNotifier:
    def __init__(self) -> None:
        self.send = AsyncMock(return_value=SLOT)
        self.release_throttle = AsyncMock()


def build_uow(
    session: FakeAsyncSession,
    users_repo: FakeUsersRepository,
) -> FakeUnitOfWork:
    return FakeUnitOfWork(session=session, repositories={"users": users_repo})


@pytest.mark.asyncio
async def test_register_usecase_creates_user_and_sends_email(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(email="john@example.com")
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = RegisterUseCase(uow=uow, notifier=notifier)
    data = CreateUserModel(
        first_name="John",
        last_name="Doe",
        email="john@example.com",
        username="john_doe",
        phone_number="+1234567890",
        password="StrongPass1!",
    )

    call_order: list[str] = []
    uow.flush = AsyncMock(side_effect=lambda: call_order.append("flush"))
    notifier.send = AsyncMock(side_effect=lambda **_: call_order.append("notify"))
    uow.commit = AsyncMock(side_effect=lambda: call_order.append("commit"))

    result = await use_case.execute(data=data)

    assert isinstance(result, UserProfileViewModel)
    created_data = users_repo.create.await_args.kwargs["data"]
    assert created_data["password_hash"] != data.password
    notifier.send.assert_awaited_once()
    users_repo.create.assert_awaited_once()
    uow.commit.assert_awaited_once()
    # A duplicate fails at the flush, before it could claim the send window of
    # the account that owns the address.
    assert call_order == ["flush", "notify", "commit"]
    assert notifier.send.await_args.kwargs == {
        "uow": uow,
        "user": user,
        "throttle_key": USER_AUTH_REALM.keys.link_sends(
            VERIFICATION_PURPOSE, user.email
        ),
    }
    logged_actor, logged_event = uow.published[0]
    # Anonymous: filling in the form proves nothing about owning the address.
    assert logged_actor.actor_type is ActorType.ANONYMOUS
    assert logged_event.code == "user.registered"
    assert logged_event.object_id == user.id


@pytest.mark.asyncio
async def test_register_usecase_propagates_notifier_failure(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(email="john@example.com")
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = RuntimeError("outbox insert failed")
    use_case = RegisterUseCase(uow=uow, notifier=notifier)
    data = CreateUserModel(
        first_name="John",
        last_name="Doe",
        email="john@example.com",
        username="john_doe",
        phone_number="+1234567890",
        password="StrongPass1!",
    )

    with pytest.raises(RuntimeError, match="outbox insert failed"):
        await use_case.execute(data=data)

    notifier.send.assert_awaited_once()
    uow.commit.assert_not_awaited()
    uow.rollback.assert_awaited_once()


@pytest.mark.asyncio
async def test_resend_verification_returns_success_on_missing_user(
    fake_session: FakeAsyncSession,
) -> None:
    users_repo = FakeUsersRepository(user=None)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = SendVerificationUseCase(uow=uow, notifier=notifier)

    data = ResendVerificationModel(email="missing@example.com")
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_not_awaited()
    uow.commit.assert_not_awaited()
    # The response is a lie by design (anti-enumeration), and the log is where
    # it must not be repeated: nothing was requested for any account here.
    assert uow.published == []


@pytest.mark.asyncio
async def test_resend_verification_success(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = SendVerificationUseCase(uow=uow, notifier=notifier)

    call_order: list[str] = []
    notifier.send = AsyncMock(side_effect=lambda **_: call_order.append("notify"))
    uow.commit = AsyncMock(side_effect=lambda: call_order.append("commit"))

    result = await use_case.execute(data=ResendVerificationModel(email=user.email))

    assert result == SuccessResponse(success=True)
    expected_throttle_key = USER_AUTH_REALM.keys.link_sends(
        VERIFICATION_PURPOSE, user.email
    )
    notifier.send.assert_awaited_once_with(
        uow=uow, user=user, throttle_key=expected_throttle_key
    )
    uow.commit.assert_awaited_once()
    assert call_order == ["notify", "commit"]


@pytest.mark.asyncio
async def test_resend_verification_skips_if_throttled(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = InstanceProcessingException("throttled")
    use_case = SendVerificationUseCase(uow=uow, notifier=notifier)

    data = ResendVerificationModel(email=user.email)
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_awaited_once()
    assert notifier.send.await_args.kwargs["uow"] is uow
    uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_resend_verification_releases_throttle_when_commit_fails(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = SendVerificationUseCase(uow=uow, notifier=notifier)
    uow.commit = AsyncMock(side_effect=RuntimeError("commit failed"))

    with pytest.raises(RuntimeError, match="commit failed"):
        await use_case.execute(
            data=ResendVerificationModel(email=user.email),
        )

    notifier.release_throttle.assert_awaited_once_with(SLOT)


@pytest.mark.asyncio
async def test_resend_verification_user_already_verified(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(is_verified=True)
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = SendVerificationUseCase(uow=uow, notifier=notifier)

    data = ResendVerificationModel(email=user.email)
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_not_awaited()
    uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_request_success(
    fake_session: FakeAsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = get_utc_now()
    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_request.get_utc_now", ProvideValue(now)
    )
    user = build_user()
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = ResetPasswordRequestUseCase(uow=uow, notifier=notifier)

    call_order: list[str] = []
    notifier.send = AsyncMock(side_effect=lambda **_: call_order.append("notify"))
    uow.commit = AsyncMock(side_effect=lambda: call_order.append("commit"))

    data = SendResetPasswordRequestModel(email=user.email)
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    expected_throttle_key = USER_AUTH_REALM.keys.link_sends(
        RESET_PASSWORD_PURPOSE, user.email
    )
    notifier.send.assert_awaited_once_with(
        uow=uow, user=user, throttle_key=expected_throttle_key, requested_at=now
    )
    uow.commit.assert_awaited_once()
    assert call_order == ["notify", "commit"]
    assert uow.published_codes == ["user.password_reset_requested"]


@pytest.mark.asyncio
async def test_reset_password_request_releases_throttle_when_commit_fails(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = ResetPasswordRequestUseCase(uow=uow, notifier=notifier)
    uow.commit = AsyncMock(side_effect=RuntimeError("commit failed"))

    with pytest.raises(RuntimeError, match="commit failed"):
        await use_case.execute(
            data=SendResetPasswordRequestModel(email=user.email),
        )

    notifier.release_throttle.assert_awaited_once_with(SLOT)


@pytest.mark.asyncio
async def test_reset_password_request_skips_if_throttled(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = InstanceProcessingException("throttled")
    use_case = ResetPasswordRequestUseCase(uow=uow, notifier=notifier)

    data = SendResetPasswordRequestModel(email=user.email)
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_awaited_once()
    assert notifier.send.await_args.kwargs["uow"] is uow
    uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_request_user_not_found(
    fake_session: FakeAsyncSession,
) -> None:
    users_repo = FakeUsersRepository(user=None)
    uow = build_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = ResetPasswordRequestUseCase(uow=uow, notifier=notifier)

    data = SendResetPasswordRequestModel(email="missing@example.com")
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_not_awaited()
    uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_confirm_success(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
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

    use_case = ResetPasswordConfirmUseCase(
        uow=uow, redis_client=fake_redis, cache=cache
    )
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
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    token = await build_reset_password_token({"email": user.email}, fake_redis)

    result = await ResetPasswordConfirmUseCase(uow, fake_redis, cache).execute(
        ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert result == SuccessResponse(success=True)
    assert users_repo.update.await_args.args[1]["is_verified"] is True
    assert uow.published_codes == ["user.password_reset", "user.email_verified"]


@pytest.mark.asyncio
async def test_reset_password_confirm_invalid_mode(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    users_repo = FakeUsersRepository(user=build_user())
    uow = build_uow(fake_session, users_repo)
    payload = {
        "email": "user@example.com",
        "mode": "other",
        "iat": int(datetime.now(timezone.utc).timestamp()),
        "exp": int((datetime.now(timezone.utc) + timedelta(hours=1)).timestamp()),
        "iss": config.jwt.JWT_ISSUER,
        "aud": config.jwt.JWT_AUDIENCE,
        "sub": "user@example.com",
        "identifier": "user@example.com",
    }
    token = jwt.encode(
        payload, config.jwt.JWT_USER_RESET_PASSWORD_SECRET_KEY, config.jwt.ALGORITHM
    )

    use_case = ResetPasswordConfirmUseCase(
        uow=uow, redis_client=fake_redis, cache=cache
    )
    result = await use_case.execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert result == SuccessResponse(success=False)


@pytest.mark.asyncio
async def test_reset_password_confirm_rejects_inactive_jti(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    token = await build_reset_password_token({"email": user.email}, fake_redis)
    await fake_redis.delete(
        USER_AUTH_REALM.keys.one_time(RESET_PASSWORD_PURPOSE, user.email)
    )

    use_case = ResetPasswordConfirmUseCase(
        uow=uow, redis_client=fake_redis, cache=cache
    )
    result = await use_case.execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert result == SuccessResponse(success=False)
    uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_reset_password_confirm_redis_failure_skips_commit(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    invalidate_mock = AsyncMock(side_effect=RuntimeError("redis down"))
    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_confirm.invalidate_all_sessions",
        invalidate_mock,
    )
    token = await build_reset_password_token({"email": user.email}, fake_redis)
    use_case = ResetPasswordConfirmUseCase(
        uow=uow, redis_client=fake_redis, cache=cache
    )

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


@pytest.mark.asyncio
async def test_reset_password_confirm_cannot_reuse_successful_token(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    invalidate_mock = AsyncMock()
    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_confirm.invalidate_all_sessions",
        invalidate_mock,
    )
    token = await build_reset_password_token({"email": user.email}, fake_redis)
    use_case = ResetPasswordConfirmUseCase(
        uow=uow, redis_client=fake_redis, cache=cache
    )

    first_result = await use_case.execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )
    second_result = await use_case.execute(
        data=ResetPasswordModel(token=token, password="StrongPass1!")
    )

    assert first_result == SuccessResponse(success=True)
    assert second_result == SuccessResponse(success=False)
    assert invalidate_mock.await_count == 1


@pytest.mark.asyncio
async def test_reset_password_confirm_commit_failure_after_invalidation_consumes_token(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    uow.commit = AsyncMock(side_effect=RuntimeError("db down"))
    invalidate_mock = AsyncMock()
    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_confirm.invalidate_all_sessions",
        invalidate_mock,
    )
    token = await build_reset_password_token({"email": user.email}, fake_redis)
    use_case = ResetPasswordConfirmUseCase(
        uow=uow, redis_client=fake_redis, cache=cache
    )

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


@pytest.mark.asyncio
async def test_verify_email_usecase_user_not_found(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    users_repo = FakeUsersRepository(user=None)
    uow = build_uow(fake_session, users_repo)
    use_case = VerifyEmailUseCase(uow=uow, redis_client=fake_redis, cache=cache)

    token = await build_verification_token({"email": "missing@example.com"}, fake_redis)

    result = await use_case.execute(token)

    assert result == SuccessResponse(success=False)


@pytest.mark.asyncio
async def test_verify_email_usecase_already_verified(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    user = build_user(is_verified=True)
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    use_case = VerifyEmailUseCase(uow=uow, redis_client=fake_redis, cache=cache)

    token = await build_verification_token({"email": user.email}, fake_redis)

    result = await use_case.execute(token)

    assert result == SuccessResponse(success=True)
    assert (
        await fake_redis.exists(
            USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, user.email)
        )
        == 0
    )


@pytest.mark.asyncio
async def test_verify_email_usecase_success(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    use_case = VerifyEmailUseCase(uow=uow, redis_client=fake_redis, cache=cache)
    cache_key = user_cache_keys.summary(user.id)
    await cache.set(cache_key, {"name": "stale"}, ttl=60)
    cache_invalidate_spy = AsyncMock(wraps=cache.invalidate)
    cache.invalidate = cache_invalidate_spy  # type: ignore[method-assign]

    token = await build_verification_token({"email": user.email}, fake_redis)

    result = await use_case.execute(token)

    assert result == SuccessResponse(success=True)
    uow.commit.assert_awaited_once()
    uow.flush.assert_not_awaited()
    # Pre-commit bump plus the after-commit hook's second bump.
    assert cache_invalidate_spy.await_count == 2
    assert (
        await fake_redis.exists(
            USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, user.email)
        )
        == 0
    )
    assert await cache.get(cache_key) is None
    logged_actor, logged_event = uow.published[0]
    # Attributed to the account: the spent token proved the caller reads that
    # mailbox, which is the whole claim verification makes.
    assert logged_actor.actor_id == user.id
    assert logged_event.code == "user.email_verified"


@pytest.mark.asyncio
async def test_verify_email_usecase_expired_token(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    users_repo = FakeUsersRepository(user=None)
    uow = build_uow(fake_session, users_repo)
    use_case = VerifyEmailUseCase(uow=uow, redis_client=fake_redis, cache=cache)

    payload = {
        "email": "user@example.com",
        "iat": int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp()),
        "exp": int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp()),
        "iss": config.jwt.JWT_ISSUER,
        "aud": config.jwt.JWT_AUDIENCE,
        "sub": "user@example.com",
    }
    token = jwt.encode(
        payload, config.jwt.JWT_USER_VERIFY_SECRET_KEY, config.jwt.ALGORITHM
    )

    result = await use_case.execute(token)

    assert result == SuccessResponse(success=False)


@pytest.mark.asyncio
async def test_verify_email_usecase_rejects_inactive_jti(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    use_case = VerifyEmailUseCase(uow=uow, redis_client=fake_redis, cache=cache)
    token = await build_verification_token({"email": user.email}, fake_redis)
    await fake_redis.delete(
        USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, user.email)
    )

    result = await use_case.execute(token)

    assert result == SuccessResponse(success=False)
    uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_verify_email_usecase_cannot_reuse_successful_token(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    use_case = VerifyEmailUseCase(uow=uow, redis_client=fake_redis, cache=cache)
    token = await build_verification_token({"email": user.email}, fake_redis)

    first_result = await use_case.execute(token)

    assert first_result == SuccessResponse(success=True)

    use_case = VerifyEmailUseCase(uow=uow.fresh(), redis_client=fake_redis, cache=cache)
    second_result = await use_case.execute(token)

    assert second_result == SuccessResponse(success=False)


@pytest.mark.asyncio
async def test_verify_email_usecase_commit_failure_still_consumes_the_token(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    """The link is spent before the transaction runs, and a failure keeps it spent.

    Handing it back on failure is what would let two concurrent clicks through:
    the price of the single-use guarantee is a new link after a failed commit.
    """
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user=user, updated_user=user)
    uow = build_uow(fake_session, users_repo)
    uow.commit = AsyncMock(side_effect=RuntimeError("db down"))
    use_case = VerifyEmailUseCase(uow=uow, redis_client=fake_redis, cache=cache)
    token = await build_verification_token({"email": user.email}, fake_redis)

    with pytest.raises(RuntimeError, match="db down"):
        await use_case.execute(token)

    assert (
        await fake_redis.exists(
            USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, user.email)
        )
        == 0
    )
    uow.flush.assert_not_awaited()
    uow.rollback.assert_awaited_once()


def registration() -> CreateUserModel:
    return CreateUserModel(
        first_name="John",
        last_name="Doe",
        email="john@example.com",
        username="john_doe",
        phone_number="+1234567890",
        password="StrongPass1!",
    )


@pytest.mark.asyncio
async def test_register_succeeds_without_mail_while_the_throttle_is_busy(
    fake_session: FakeAsyncSession,
) -> None:
    uow = build_uow(fake_session, FakeUsersRepository(user=build_user()))
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = InstanceProcessingException("throttled")

    await RegisterUseCase(uow=uow, notifier=notifier).execute(data=registration())

    notifier.send.assert_awaited_once()
    uow.commit.assert_awaited_once()
    assert uow.published_codes == ["user.registered"]


@pytest.mark.asyncio
async def test_register_sends_unthrottled_while_redis_is_down(
    fake_session: FakeAsyncSession,
) -> None:
    """The throttle must not make registration depend on Redis."""
    user = build_user()
    uow = build_uow(fake_session, FakeUsersRepository(user=user))
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = [RedisConnectionError("down"), None]

    await RegisterUseCase(uow=uow, notifier=notifier).execute(data=registration())

    assert notifier.send.await_args.kwargs == {"uow": uow, "user": user}
    uow.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_duplicate_registration_claims_nothing(
    fake_session: FakeAsyncSession,
) -> None:
    """It would otherwise hold the window of the account owning the address."""
    uow = build_uow(fake_session, FakeUsersRepository(user=build_user()))
    uow.flush = AsyncMock(side_effect=RuntimeError("duplicate"))
    notifier = FakeEmailNotifier()

    with pytest.raises(RuntimeError, match="duplicate"):
        await RegisterUseCase(uow=uow, notifier=notifier).execute(data=registration())

    notifier.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("failing", ["publish", "commit"])
async def test_register_releases_the_throttle_when_a_later_step_fails(
    failing: str, fake_session: FakeAsyncSession
) -> None:
    uow = build_uow(fake_session, FakeUsersRepository(user=build_user()))
    setattr(uow, failing, AsyncMock(side_effect=RuntimeError("failed")))
    notifier = FakeEmailNotifier()

    with pytest.raises(RuntimeError, match="failed"):
        await RegisterUseCase(uow=uow, notifier=notifier).execute(data=registration())

    notifier.release_throttle.assert_awaited_once_with(SLOT)


@pytest.mark.asyncio
async def test_reset_password_request_releases_throttle_when_publish_fails(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user()
    uow = build_uow(fake_session, FakeUsersRepository(user=user))
    uow.publish = AsyncMock(side_effect=RuntimeError("publish failed"))
    notifier = FakeEmailNotifier()

    with pytest.raises(RuntimeError, match="publish failed"):
        await ResetPasswordRequestUseCase(uow=uow, notifier=notifier).execute(
            data=SendResetPasswordRequestModel(email=user.email)
        )

    notifier.release_throttle.assert_awaited_once_with(SLOT)


@pytest.mark.asyncio
@pytest.mark.parametrize("is_verified", [True, False])
async def test_a_blocked_account_is_sent_no_link(
    is_verified: bool, fake_session: FakeAsyncSession
) -> None:
    """Refused before the throttle claim: a busy window would show in the answer
    time of the next request and outlive an unblock."""
    user = build_user(is_active=False, is_verified=is_verified)
    uow = build_uow(fake_session, FakeUsersRepository(user=user))
    notifier = FakeEmailNotifier()

    resent = await SendVerificationUseCase(uow=uow, notifier=notifier).execute(
        data=ResendVerificationModel(email=user.email)
    )
    reset = await ResetPasswordRequestUseCase(
        uow=uow.fresh(), notifier=notifier
    ).execute(data=SendResetPasswordRequestModel(email=user.email))

    assert resent == reset == SuccessResponse(success=True)
    notifier.send.assert_not_awaited()
    assert uow.published == []


@pytest.mark.asyncio
async def test_reset_password_confirm_refuses_a_blocked_account(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    """Hashed first, or the fast refusal tells a blocked account apart."""
    user = build_user(is_active=False)
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    hashed = AsyncMock(return_value="hash")
    wipe = AsyncMock()
    module = "src.user.auth.usecases.reset_password_confirm"
    monkeypatch.setattr(f"{module}.hash_password", hashed)
    monkeypatch.setattr(f"{module}.invalidate_all_sessions", wipe)
    failures_key = USER_AUTH_REALM.keys.login_failures(user.email)
    await fake_redis.setex(failures_key, 600, "25")
    token = await build_reset_password_token({"email": user.email}, fake_redis)

    result = await ResetPasswordConfirmUseCase(
        uow=uow, redis_client=fake_redis, cache=cache
    ).execute(data=ResetPasswordModel(token=token, password="StrongPass1!"))

    assert result == SuccessResponse(success=False)
    hashed.assert_awaited_once()
    users_repo.get_single.assert_awaited_once_with(
        fake_session, for_update=True, populate_existing=True, email=user.email
    )
    users_repo.update.assert_not_awaited()
    wipe.assert_not_awaited()
    assert await fake_redis.get(failures_key) == "25"
    assert uow.published == []


@pytest.mark.asyncio
@pytest.mark.parametrize("is_verified", [True, False])
async def test_verify_email_refuses_a_blocked_account(
    is_verified: bool,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    """A blocked account that is already verified too: success would confirm it."""
    user = build_user(is_active=False, is_verified=is_verified)
    users_repo = FakeUsersRepository(user=user)
    uow = build_uow(fake_session, users_repo)
    token = await build_verification_token({"email": user.email}, fake_redis)

    result = await VerifyEmailUseCase(
        uow=uow, redis_client=fake_redis, cache=cache
    ).execute(token)

    assert result == SuccessResponse(success=False)
    users_repo.update.assert_not_awaited()
    assert uow.published == []


@pytest.mark.asyncio
async def test_verify_email_decides_on_the_locked_row(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    """A row deleted meanwhile is not a verified one, whatever was read before."""
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user=user)
    users_repo.update = AsyncMock(return_value=None)
    uow = build_uow(fake_session, users_repo)
    token = await build_verification_token({"email": user.email}, fake_redis)

    result = await VerifyEmailUseCase(
        uow=uow, redis_client=fake_redis, cache=cache
    ).execute(token)

    assert result == SuccessResponse(success=False)
    users_repo.get_single.assert_awaited_once_with(
        fake_session, for_update=True, populate_existing=True, email=user.email
    )
    assert uow.published == []
    uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_verify_email_spends_the_token_with_no_transaction_open(
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    cache: InMemoryCache,
) -> None:
    """A slow Redis would otherwise hold a pooled connection idle in transaction."""
    user = build_user(is_verified=False)
    uow = build_uow(fake_session, FakeUsersRepository(user=user))
    in_transaction: list[bool] = []

    async def decode(*_: object, **__: object) -> str:
        in_transaction.append(fake_session.in_transaction())
        return user.email

    monkeypatch.setattr(
        "src.user.auth.usecases.verify_email.decode_one_time_token", decode
    )

    await VerifyEmailUseCase(uow=uow, redis_client=fake_redis, cache=cache).execute(
        "token"
    )

    assert in_transaction == [False]


async def test_register_logs_the_id_and_no_personal_data(
    fake_session: FakeAsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    user = build_user()
    uow = build_uow(fake_session, FakeUsersRepository(user=user))

    with capture_logger(caplog, register_module.logger):
        await RegisterUseCase(uow=uow, notifier=FakeEmailNotifier()).execute(
            data=registration()
        )

    assert f"User {user.id} registered" in caplog.text
    for value in ("john_doe", "john@example.com", "+1234567890"):
        assert value not in caplog.text


@pytest.mark.parametrize("flow", ["register", "resend", "reset"])
async def test_a_request_cancelled_at_its_commit_releases_the_throttle(
    flow: str, fake_session: FakeAsyncSession
) -> None:
    """A dropped request rolls the mail back, so its claim must go too."""
    user = build_user(is_verified=False)
    uow = build_uow(fake_session, FakeUsersRepository(user=user))
    uow.commit = AsyncMock(side_effect=asyncio.CancelledError)
    notifier = FakeEmailNotifier()

    with pytest.raises(asyncio.CancelledError):
        if flow == "register":
            await RegisterUseCase(uow, notifier).execute(registration())
        elif flow == "resend":
            await SendVerificationUseCase(uow, notifier).execute(
                ResendVerificationModel(email=user.email)
            )
        else:
            await ResetPasswordRequestUseCase(uow, notifier).execute(
                SendResetPasswordRequestModel(email=user.email)
            )

    notifier.release_throttle.assert_awaited_once_with(SLOT)
