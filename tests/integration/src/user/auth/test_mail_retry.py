"""What a retried mail reads before it goes out: the real account and event log."""

from collections.abc import AsyncGenerator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from src.core.database.uow import ApplicationUnitOfWork
from src.core.utils.datetime_utils import get_utc_now
from src.event_log.actor import Actor
from src.event_log.events import DomainEvent
from src.event_log.models import EventLog
from src.user.auth.tasks import (
    send_reset_password_email_task,
    send_verification_email_task,
)
from src.user.events import (
    UserPasswordChanged,
    UserPasswordReset,
    UserPasswordResetRequested,
    UserSignedIn,
)
from src.user.models import User
from tests.factories.user_factory import build_user
from tests.fakes.email import MockMailer
from tests.fakes.redis import InMemoryRedis
from tests.helpers.providers import ProvideValue

pytestmark = pytest.mark.asyncio(loop_scope="session")

HOUR = timedelta(hours=1)


class Retry:
    def __init__(self, engine: AsyncEngine, mailer: MockMailer) -> None:
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.mailer = mailer
        self.users: list[User] = []

    async def account(self, **values: Any) -> User:
        marker = uuid4().hex
        user = build_user(email=f"{marker}@example.com", username=marker)
        for name, value in values.items():
            setattr(user, name, value)
        async with self.sessions() as session:
            session.add(user)
            await session.commit()
        self.users.append(user)
        return user

    async def record(self, event: DomainEvent) -> None:
        async with self.sessions() as session, ApplicationUnitOfWork(session) as uow:
            await uow.publish(Actor.system(), event)
            await uow.commit()

    async def sends(self, task: Any, user: User, **kwargs: Any) -> bool:
        """Whether the retry mailed anything, sending outside a transaction."""
        self.mailer.sent_template_emails.clear()
        async with self.sessions() as session:
            self._watch(session)
            await task(
                user.email,
                "John Doe",
                retry=True,
                redis_client=InMemoryRedis(),
                session=session,
                **kwargs,
            )
        return bool(self.mailer.sent_template_emails)

    def _watch(self, session: AsyncSession) -> None:
        send = MockMailer.send_template

        async def send_outside_a_transaction(*args: Any, **kwargs: Any) -> None:
            assert not session.in_transaction()
            await send(self.mailer, *args, **kwargs)

        self.mailer.send_template = AsyncMock(  # type: ignore[method-assign]
            side_effect=send_outside_a_transaction
        )


@pytest_asyncio.fixture(loop_scope="session")
async def retry(
    integration_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[Retry]:
    mailer = MockMailer()
    monkeypatch.setattr("src.user.auth.tasks.get_mailer", ProvideValue(mailer))
    retry = Retry(integration_engine, mailer)
    yield retry
    ids = [user.id for user in retry.users]
    async with retry.sessions() as session:
        await session.execute(delete(EventLog).where(EventLog.object_id.in_(ids)))
        await session.execute(delete(User).where(User.id.in_(ids)))
        await session.commit()


@pytest.mark.parametrize("event", [UserPasswordReset, UserPasswordChanged])
async def test_a_reset_retry_stops_on_a_password_set_after_the_request(
    event: type[DomainEvent], retry: Retry
) -> None:
    user = await retry.account()
    await retry.record(event(object_id=user.id))
    now = get_utc_now()

    before, after = (now - HOUR).isoformat(), (now + HOUR).isoformat()
    assert not await retry.sends(
        send_reset_password_email_task, user, requested_at=before
    )
    assert await retry.sends(send_reset_password_email_task, user, requested_at=after)


async def test_a_reset_retry_ignores_other_events_and_other_accounts(
    retry: Retry,
) -> None:
    user, other = await retry.account(), await retry.account()
    await retry.record(UserPasswordReset(object_id=other.id))
    await retry.record(UserPasswordResetRequested(object_id=user.id))
    await retry.record(UserSignedIn(object_id=user.id))

    assert await retry.sends(
        send_reset_password_email_task,
        user,
        requested_at=(get_utc_now() - HOUR).isoformat(),
    )


@pytest.mark.parametrize(
    ("values", "verification", "reset"),
    [
        ({"is_verified": False}, True, True),
        ({"is_verified": True}, False, True),
        ({"is_verified": False, "is_active": False}, False, False),
        ({"is_verified": False, "is_deleted": True}, False, False),
    ],
    ids=["pending", "verified", "blocked", "deleted"],
)
async def test_a_retry_follows_the_state_of_the_account(
    values: dict[str, bool], verification: bool, reset: bool, retry: Retry
) -> None:
    if values.get("is_deleted"):
        values = {**values, "deleted_at": get_utc_now()}
    user = await retry.account(**values)

    assert await retry.sends(send_verification_email_task, user) is verification
    assert await retry.sends(send_reset_password_email_task, user) is reset
