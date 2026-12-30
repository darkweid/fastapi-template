import asyncio
from unittest.mock import AsyncMock

import pytest
import redis.exceptions as redis_exc

from src.core.errors.exceptions import InstanceProcessingException
from src.event_log.enums import ActorType
from src.user.auth.realm import (
    USER_AUTH_REALM,
    VERIFICATION_PURPOSE,
)
from src.user.auth.schemas import (
    CreateUserModel,
)
from src.user.auth.usecases import register as register_module
from src.user.auth.usecases.register import RegisterUseCase
from src.user.schemas import UserProfileViewModel
from tests.fakes.db import FakeAsyncSession
from tests.fakes.email_notifier import SLOT, FakeEmailNotifier
from tests.fakes.users import FakeUsersRepository, users_uow
from tests.helpers.logs import capture_logger


def registration() -> CreateUserModel:
    return CreateUserModel(
        first_name="John",
        last_name="Doe",
        email="john@example.com",
        username="john_doe",
        phone_number="+1234567890",
        password="StrongPass1!",
    )


async def test_register_usecase_creates_user_and_sends_email(
    fake_session: FakeAsyncSession,
) -> None:
    users_repo = FakeUsersRepository()
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    use_case = RegisterUseCase(uow=uow, notifier=notifier)
    data = registration()

    call_order: list[str] = []
    flush = uow.flush

    async def recorded_flush() -> None:
        call_order.append("flush")
        await flush()

    uow.flush = AsyncMock(side_effect=recorded_flush)
    notifier.send = AsyncMock(side_effect=lambda **_: call_order.append("notify"))
    uow.commit = AsyncMock(side_effect=lambda: call_order.append("commit"))

    result = await use_case.execute(data=data)

    user = users_repo.rows[-1]
    assert isinstance(result, UserProfileViewModel)
    assert (result.id, result.email) == (user.id, "john@example.com")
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


async def test_register_usecase_propagates_notifier_failure(
    fake_session: FakeAsyncSession,
) -> None:
    users_repo = FakeUsersRepository()
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = RuntimeError("outbox insert failed")
    use_case = RegisterUseCase(uow=uow, notifier=notifier)
    data = registration()

    with pytest.raises(RuntimeError, match="outbox insert failed"):
        await use_case.execute(data=data)

    notifier.send.assert_awaited_once()
    uow.commit.assert_not_awaited()
    uow.rollback.assert_awaited_once()


async def test_register_succeeds_without_mail_while_the_throttle_is_busy(
    fake_session: FakeAsyncSession,
) -> None:
    uow = users_uow(fake_session, FakeUsersRepository())
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = InstanceProcessingException("throttled")

    await RegisterUseCase(uow=uow, notifier=notifier).execute(data=registration())

    notifier.send.assert_awaited_once()
    uow.commit.assert_awaited_once()
    assert uow.published_codes == ["user.registered"]


async def test_register_sends_unthrottled_while_redis_is_down(
    fake_session: FakeAsyncSession,
) -> None:
    """The throttle must not make registration depend on Redis."""
    users_repo = FakeUsersRepository()
    uow = users_uow(fake_session, users_repo)
    notifier = FakeEmailNotifier()
    notifier.send.side_effect = [redis_exc.ConnectionError("down"), None]

    await RegisterUseCase(uow=uow, notifier=notifier).execute(data=registration())

    assert notifier.send.await_args.kwargs == {
        "uow": uow,
        "user": users_repo.rows[-1],
    }
    uow.commit.assert_awaited_once()


async def test_a_duplicate_registration_claims_nothing(
    fake_session: FakeAsyncSession,
) -> None:
    """It would otherwise hold the window of the account owning the address."""
    uow = users_uow(fake_session, FakeUsersRepository())
    uow.flush = AsyncMock(side_effect=RuntimeError("duplicate"))
    notifier = FakeEmailNotifier()

    with pytest.raises(RuntimeError, match="duplicate"):
        await RegisterUseCase(uow=uow, notifier=notifier).execute(data=registration())

    notifier.send.assert_not_awaited()


@pytest.mark.parametrize("failing", ["publish", "commit"])
async def test_register_releases_the_throttle_when_a_later_step_fails(
    failing: str, fake_session: FakeAsyncSession
) -> None:
    uow = users_uow(fake_session, FakeUsersRepository())
    setattr(uow, failing, AsyncMock(side_effect=RuntimeError("failed")))
    notifier = FakeEmailNotifier()

    with pytest.raises(RuntimeError, match="failed"):
        await RegisterUseCase(uow=uow, notifier=notifier).execute(data=registration())

    notifier.release_throttle.assert_awaited_once_with(SLOT)


async def test_register_logs_the_id_and_no_personal_data(
    fake_session: FakeAsyncSession, caplog: pytest.LogCaptureFixture
) -> None:
    users_repo = FakeUsersRepository()
    uow = users_uow(fake_session, users_repo)

    with capture_logger(caplog, register_module.logger):
        await RegisterUseCase(uow=uow, notifier=FakeEmailNotifier()).execute(
            data=registration()
        )

    assert f"User {users_repo.rows[-1].id} registered" in caplog.text
    for value in ("john_doe", "john@example.com", "+1234567890"):
        assert value not in caplog.text


async def test_a_registration_cancelled_at_its_commit_releases_the_throttle(
    fake_session: FakeAsyncSession,
) -> None:
    """A dropped request rolls the mail back, so its claim must go too."""
    uow = users_uow(fake_session, FakeUsersRepository())
    uow.commit = AsyncMock(side_effect=asyncio.CancelledError)
    notifier = FakeEmailNotifier()

    with pytest.raises(asyncio.CancelledError):
        await RegisterUseCase(uow, notifier).execute(registration())

    notifier.release_throttle.assert_awaited_once_with(SLOT)
