import asyncio
from unittest.mock import AsyncMock

import pytest

from src.core.errors.exceptions import InstanceProcessingException
from src.core.schemas import SuccessResponse
from src.core.utils.datetime_utils import get_utc_now
from src.user.auth.realm import (
    RESET_PASSWORD_PURPOSE,
    USER_AUTH_REALM,
    VERIFICATION_PURPOSE,
)
from src.user.auth.schemas import (
    ResendVerificationModel,
    SendResetPasswordRequestModel,
)
from src.user.auth.usecases import reset_password_request as reset_request_module
from src.user.auth.usecases.resend_verification import SendVerificationUseCase
from src.user.auth.usecases.reset_password_request import ResetPasswordRequestUseCase
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession
from tests.fakes.email_notifier import SLOT, FakeEmailNotifier
from tests.fakes.users import FakeUsersRepository, users_uow
from tests.helpers.logs import capture_logger
from tests.helpers.providers import ProvideValue


async def test_resend_verification_returns_success_on_missing_user(
    fake_session: FakeAsyncSession,
) -> None:
    users_repo = FakeUsersRepository()
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = SendVerificationUseCase(uow=uow, notifier=notifier)

    data = ResendVerificationModel(email="missing@example.com")
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_not_awaited()
    uow.commit.assert_not_awaited()
    # The response hides that nothing was requested for any account; the log
    # must not claim otherwise.
    assert uow.published == []


async def test_resend_verification_success(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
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


async def test_resend_verification_skips_if_throttled(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = InstanceProcessingException("throttled")
    use_case = SendVerificationUseCase(uow=uow, notifier=notifier)

    data = ResendVerificationModel(email=user.email)
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_awaited_once()
    assert notifier.send.await_args.kwargs["uow"] is uow
    uow.commit.assert_not_awaited()


async def test_resend_verification_releases_throttle_when_commit_fails(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(is_verified=False)
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = SendVerificationUseCase(uow=uow, notifier=notifier)
    uow.commit = AsyncMock(side_effect=RuntimeError("commit failed"))

    with pytest.raises(RuntimeError, match="commit failed"):
        await use_case.execute(
            data=ResendVerificationModel(email=user.email),
        )

    notifier.release_throttle.assert_awaited_once_with(SLOT)


async def test_resend_verification_user_already_verified(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user(is_verified=True)
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = SendVerificationUseCase(uow=uow, notifier=notifier)

    data = ResendVerificationModel(email=user.email)
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_not_awaited()
    uow.commit.assert_not_awaited()


async def test_reset_password_request_success(
    fake_session: FakeAsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = get_utc_now()
    monkeypatch.setattr(
        "src.user.auth.usecases.reset_password_request.get_utc_now", ProvideValue(now)
    )
    user = build_user()
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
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


async def test_reset_password_request_releases_throttle_when_commit_fails(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = ResetPasswordRequestUseCase(uow=uow, notifier=notifier)
    uow.commit = AsyncMock(side_effect=RuntimeError("commit failed"))

    with pytest.raises(RuntimeError, match="commit failed"):
        await use_case.execute(
            data=SendResetPasswordRequestModel(email=user.email),
        )

    notifier.release_throttle.assert_awaited_once_with(SLOT)


async def test_reset_password_request_skips_if_throttled(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user()
    users_repo = FakeUsersRepository(user)
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = InstanceProcessingException("throttled")
    use_case = ResetPasswordRequestUseCase(uow=uow, notifier=notifier)

    data = SendResetPasswordRequestModel(email=user.email)
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_awaited_once()
    assert notifier.send.await_args.kwargs["uow"] is uow
    uow.commit.assert_not_awaited()


async def test_reset_password_request_user_not_found(
    fake_session: FakeAsyncSession,
) -> None:
    users_repo = FakeUsersRepository()
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = ResetPasswordRequestUseCase(uow=uow, notifier=notifier)

    data = SendResetPasswordRequestModel(email="missing@example.com")
    result = await use_case.execute(data=data)

    assert result == SuccessResponse(success=True)
    notifier.send.assert_not_awaited()
    uow.commit.assert_not_awaited()


async def test_reset_password_request_releases_throttle_when_publish_fails(
    fake_session: FakeAsyncSession,
) -> None:
    user = build_user()
    uow = users_uow(fake_session, FakeUsersRepository(user))
    uow.publish = AsyncMock(side_effect=RuntimeError("publish failed"))
    notifier = FakeEmailNotifier()

    with pytest.raises(RuntimeError, match="publish failed"):
        await ResetPasswordRequestUseCase(uow=uow, notifier=notifier).execute(
            data=SendResetPasswordRequestModel(email=user.email)
        )

    notifier.release_throttle.assert_awaited_once_with(SLOT)


@pytest.mark.parametrize("is_verified", [True, False])
async def test_a_blocked_account_is_sent_no_link(
    is_verified: bool, fake_session: FakeAsyncSession
) -> None:
    """Refused before the throttle claim: a busy window would show in the answer
    time of the next request and outlive an unblock."""
    user = build_user(is_active=False, is_verified=is_verified)
    uow = users_uow(fake_session, FakeUsersRepository(user))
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


@pytest.mark.parametrize("flow", ["resend", "reset"])
async def test_a_request_cancelled_at_its_commit_releases_the_throttle(
    flow: str, fake_session: FakeAsyncSession
) -> None:
    """A dropped request rolls the mail back, so its claim must go too."""
    user = build_user(is_verified=False)
    uow = users_uow(fake_session, FakeUsersRepository(user))
    uow.commit = AsyncMock(side_effect=asyncio.CancelledError)
    notifier = FakeEmailNotifier()

    with pytest.raises(asyncio.CancelledError):
        if flow == "resend":
            await SendVerificationUseCase(uow, notifier).execute(
                ResendVerificationModel(email=user.email)
            )
        else:
            await ResetPasswordRequestUseCase(uow, notifier).execute(
                SendResetPasswordRequestModel(email=user.email)
            )

    notifier.release_throttle.assert_awaited_once_with(SLOT)


@pytest.mark.parametrize("known", [True, False])
async def test_a_reset_request_logs_no_full_address(
    fake_session: FakeAsyncSession, caplog: pytest.LogCaptureFixture, known: bool
) -> None:
    user = build_user(email="someone@example.com")
    users_repo = FakeUsersRepository(*([user] if known else []))
    use_case = ResetPasswordRequestUseCase(
        uow=users_uow(fake_session, users_repo), notifier=FakeEmailNotifier()
    )

    with capture_logger(caplog, reset_request_module.logger):
        await use_case.execute(SendResetPasswordRequestModel(email=user.email))

    assert "[ResetPasswordRequest]" in caplog.text
    assert user.email not in caplog.text
