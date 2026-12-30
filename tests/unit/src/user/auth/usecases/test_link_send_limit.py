"""The limit on mailed links once the live link is spent or retired."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from scripts.app.create_admin import ensure_admin
from src.core.auth.send_throttle import BUSY_AFTER_SENDS, SEND_INTERVAL_SECONDS
from src.core.cache.memory_cache import InMemoryCache
from src.event_log.actor import Actor
from src.user.auth.schemas import (
    ResendVerificationModel,
    ResetPasswordModel,
    SendResetPasswordRequestModel,
    UserNewPassword,
    VerifyEmailRequestModel,
)
from src.user.auth.services.email_notifier import (
    get_reset_password_notifier,
    get_verification_notifier,
)
from src.user.auth.usecases.resend_verification import SendVerificationUseCase
from src.user.auth.usecases.reset_password_confirm import ResetPasswordConfirmUseCase
from src.user.auth.usecases.reset_password_request import ResetPasswordRequestUseCase
from src.user.auth.usecases.verify_email import VerifyEmailUseCase
from src.user.usecases.update_password import UpdateUserPasswordUseCase
from tests.factories.token_factory import (
    build_reset_password_token,
    build_verification_token,
)
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession, FakeUnitOfWork
from tests.fakes.email import MockMailer
from tests.fakes.redis import InMemoryRedis
from tests.helpers.providers import ProvideValue

CURRENT = "CurrentPass1!"
NEW = "StrongPass1!"


class Mailbox:
    """One unverified account whose address keeps being asked for links."""

    def __init__(self, redis: InMemoryRedis, cache: InMemoryCache) -> None:
        self.redis = redis
        self.cache = cache
        self.dispatcher = AsyncMock()
        self.user = build_user(is_verified=False, password=CURRENT)
        self.users = AsyncMock()
        self.users.get_single.return_value = self.user
        self.users.update.return_value = self.user

    def uow(self) -> FakeUnitOfWork:
        return FakeUnitOfWork(
            session=FakeAsyncSession(), repositories={"users": self.users}
        )

    async def request_reset(self) -> bool:
        """Whether the request was mailed."""
        queued = self.dispatcher.enqueue_transactional.await_count
        await ResetPasswordRequestUseCase(
            self.uow(), get_reset_password_notifier(self.dispatcher, self.redis)
        ).execute(SendResetPasswordRequestModel(email=self.user.email))
        return self.dispatcher.enqueue_transactional.await_count > queued

    async def request_verification(self) -> bool:
        """Whether the request was mailed."""
        queued = self.dispatcher.enqueue_transactional.await_count
        await SendVerificationUseCase(
            self.uow(), get_verification_notifier(self.dispatcher, self.redis)
        ).execute(ResendVerificationModel(email=self.user.email))
        return self.dispatcher.enqueue_transactional.await_count > queued

    async def deliver_reset(self) -> None:
        """First run of the reset mail queued last."""
        call = self.dispatcher.enqueue_transactional.await_args
        _, task, *arguments = call.args
        await task(
            *arguments,
            **call.kwargs,
            retry=False,
            redis_client=self.redis,
            session=FakeAsyncSession(),
        )

    async def make_busy(self) -> None:
        started = self.redis.wall_clock()
        for number in range(BUSY_AFTER_SENDS):
            now = started + number * SEND_INTERVAL_SECONDS
            self.redis.wall_clock = lambda now=now: now
            assert await self.request_reset()
            assert await self.request_verification()
        now += SEND_INTERVAL_SECONDS
        self.redis.wall_clock = lambda: now
        assert not await self.request_reset()
        assert not await self.request_verification()

    async def confirm(self, token: str) -> bool:
        result = await ResetPasswordConfirmUseCase(
            self.uow(), self.redis, self.cache
        ).execute(ResetPasswordModel(token=token, password=NEW))
        return result.success

    async def verify(self, token: str) -> bool:
        result = await VerifyEmailUseCase(self.uow(), self.redis, self.cache).execute(
            VerifyEmailRequestModel(token=token, password=CURRENT)
        )
        return result.success


@pytest.fixture
async def mailbox(fake_redis: InMemoryRedis, cache: InMemoryCache) -> Mailbox:
    mailbox = Mailbox(fake_redis, cache)
    await mailbox.make_busy()
    return mailbox


async def test_a_spent_reset_link_lets_the_next_request_be_mailed(
    mailbox: Mailbox,
) -> None:
    """The wait protects a live link; with none left it would keep the owner
    without any for hours, behind answers that say success."""
    token = await build_reset_password_token(
        {"email": mailbox.user.email}, mailbox.redis
    )

    assert await mailbox.confirm(token)

    assert await mailbox.request_reset()
    assert not await mailbox.request_verification()


@pytest.mark.parametrize("link", ["reset", "verification"])
async def test_a_link_spent_by_a_failed_attempt_can_be_asked_for_again(
    link: str, mailbox: Mailbox
) -> None:
    mailbox.users.update.side_effect = ConnectionError("down")
    claims = {"email": mailbox.user.email}

    with pytest.raises(ConnectionError, match="down"):
        if link == "reset":
            await mailbox.confirm(
                await build_reset_password_token(claims, mailbox.redis)
            )
        else:
            await mailbox.verify(await build_verification_token(claims, mailbox.redis))
    mailbox.users.update.side_effect = None

    assert await mailbox.request_reset() is (link == "reset")
    assert await mailbox.request_verification() is (link == "verification")


async def test_a_link_that_does_not_decode_resets_no_count(mailbox: Mailbox) -> None:
    """Otherwise anyone could post junk or an old link and mail the address
    without limit."""
    claims = {"email": mailbox.user.email}
    old_reset = await build_reset_password_token(claims, mailbox.redis)
    old_verification = await build_verification_token(claims, mailbox.redis)
    await build_reset_password_token(claims, mailbox.redis)
    await build_verification_token(claims, mailbox.redis)

    assert not await mailbox.confirm(old_reset)
    assert not await mailbox.confirm("junk")
    assert not await mailbox.verify(old_verification)
    assert not await mailbox.verify("junk")

    assert not await mailbox.request_reset()
    assert not await mailbox.request_verification()


async def test_a_password_change_retires_the_count_with_the_reset_link(
    mailbox: Mailbox,
) -> None:
    await UpdateUserPasswordUseCase(
        mailbox.uow(), mailbox.redis, mailbox.cache
    ).execute(
        UserNewPassword(current_password=CURRENT, password=NEW),
        mailbox.user.id,
        Actor.user(mailbox.user.id),
    )

    assert await mailbox.request_reset()
    assert not await mailbox.request_verification()


async def test_a_promotion_retires_the_counts_with_both_links(
    mailbox: Mailbox,
) -> None:
    await ensure_admin(
        mailbox.uow(),
        mailbox.redis,
        mailbox.cache,
        email=mailbox.user.email,
        password=NEW,
        first_name="Admin",
        last_name="User",
        username="admin",
        phone_number="+10000000000",
    )

    assert await mailbox.request_reset()
    assert await mailbox.request_verification()


async def test_a_mail_queued_before_the_old_link_is_spent_still_counts(
    fake_redis: InMemoryRedis, cache: InMemoryCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Spending the link clears the claim of the queued mail with the rest."""
    monkeypatch.setattr("src.user.auth.tasks.get_mailer", ProvideValue(MockMailer()))
    mailbox = Mailbox(fake_redis, cache)
    token = await build_reset_password_token({"email": mailbox.user.email}, fake_redis)
    assert await mailbox.request_reset()
    assert await mailbox.confirm(token)

    await mailbox.deliver_reset()

    assert not await mailbox.request_reset()


async def test_a_mail_whose_request_is_cancelled_after_the_commit_still_counts(
    fake_redis: InMemoryRedis, cache: InMemoryCache, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request releases the claim, yet the mail is already in the outbox."""
    monkeypatch.setattr("src.user.auth.tasks.get_mailer", ProvideValue(MockMailer()))
    mailbox = Mailbox(fake_redis, cache)
    uow = mailbox.uow()
    uow.commit = AsyncMock(side_effect=asyncio.CancelledError)
    with monkeypatch.context() as cancelled:
        cancelled.setattr(mailbox, "uow", lambda: uow)
        with pytest.raises(asyncio.CancelledError):
            await mailbox.request_reset()

    await mailbox.deliver_reset()

    assert not await mailbox.request_reset()
