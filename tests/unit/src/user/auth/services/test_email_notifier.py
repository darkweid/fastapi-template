import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from src.core.auth.send_throttle import ThrottleSlot
from src.core.errors.exceptions import InstanceProcessingException
from src.core.utils.datetime_utils import get_utc_now
from src.core.utils.security import build_throttle_key
from src.main.config import config
from src.user.auth.services.email_notifier import (
    EmailNotifier,
    get_reset_password_notifier,
    get_verification_notifier,
    logger as email_notifier_logger,
)
from src.user.auth.tasks import (
    send_reset_password_email_task,
    send_verification_email_task,
)
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeUnitOfWork
from tests.fakes.redis import InMemoryRedis
from tests.helpers.logs import capture_logger

NOTIFIER_CONFIGS = [
    pytest.param(
        send_verification_email_task,
        "We've already sent you a verification email.",
        "verification",
        "resend_verification",
        id="verification",
    ),
    pytest.param(
        send_reset_password_email_task,
        "We've already sent you a reset-password email.",
        "password reset",
        "password-reset",
        id="reset_password",
    ),
]


def build_notifier(
    dispatcher: AsyncMock,
    redis_client: InMemoryRedis,
    task: object,
    throttle_message: str,
    log_label: str,
) -> EmailNotifier:
    return EmailNotifier(
        dispatcher=dispatcher,
        redis_client=redis_client,
        task=task,  # type: ignore[arg-type]
        throttle_message=throttle_message,
        log_label=log_label,
        link_ttl_minutes=180,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task", "throttle_message", "log_label", "throttle_namespace"), NOTIFIER_CONFIGS
)
async def test_email_notifier_queues_task_with_expected_payload(
    task: object,
    throttle_message: str,
    log_label: str,
    throttle_namespace: str,
    fake_redis: InMemoryRedis,
    fake_uow: FakeUnitOfWork,
) -> None:
    dispatcher = AsyncMock()
    notifier = build_notifier(dispatcher, fake_redis, task, throttle_message, log_label)
    user = build_user(email="user@example.com")

    await notifier.send(uow=fake_uow, user=user)

    assert dispatcher.enqueue_transactional.await_args.args[:2] == (fake_uow, task)
    assert dispatcher.enqueue_transactional.await_args.args[2:] == (
        user.email,
        user.full_name,
    )
    # throttle_key travels as a keyword: a positional slot is one silent
    # mismatch away from binding the wrong value.
    assert dispatcher.enqueue_transactional.await_args.kwargs == {
        "throttle_key": None,
        "throttle_owner": None,
    }


async def test_the_request_time_travels_as_an_optional_keyword(
    fake_redis: InMemoryRedis, fake_uow: FakeUnitOfWork
) -> None:
    dispatcher = AsyncMock()
    notifier = build_notifier(
        dispatcher, fake_redis, send_reset_password_email_task, "throttled", "log"
    )
    requested_at = get_utc_now()

    await notifier.send(uow=fake_uow, user=build_user(), requested_at=requested_at)

    kwargs = dispatcher.enqueue_transactional.await_args.kwargs
    assert kwargs["requested_at"] == requested_at.isoformat()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task", "throttle_message", "log_label", "throttle_namespace"), NOTIFIER_CONFIGS
)
async def test_email_notifier_rejects_throttled_requests(
    task: object,
    throttle_message: str,
    log_label: str,
    throttle_namespace: str,
    fake_redis: InMemoryRedis,
    fake_uow: FakeUnitOfWork,
) -> None:
    notifier = build_notifier(
        AsyncMock(), fake_redis, task, throttle_message, log_label
    )
    user = build_user(email="user@example.com")
    throttle_key = build_throttle_key(throttle_namespace, user.email)
    await notifier.send(uow=fake_uow, user=user, throttle_key=throttle_key)

    with pytest.raises(InstanceProcessingException, match=throttle_message):
        await notifier.send(uow=fake_uow, user=user, throttle_key=throttle_key)


async def test_a_busy_address_waits_out_the_lifetime_of_its_link(
    fake_redis: InMemoryRedis, fake_uow: FakeUnitOfWork
) -> None:
    """Each mail retires the link before it, so one every 15 minutes all day
    would leave the owner of the address no time to use any."""
    notifier = build_notifier(
        AsyncMock(), fake_redis, send_reset_password_email_task, "throttled", "log"
    )
    started = fake_redis.wall_clock()
    user = build_user()

    async def sent_at(minute: int) -> bool:
        fake_redis.wall_clock = lambda: started + minute * 60
        try:
            await notifier.send(uow=fake_uow, user=user, throttle_key="slot")
        except InstanceProcessingException:
            return False
        return True

    sent = [minute for minute in range(0, 12 * 60, 5) if await sent_at(minute)]

    assert sent == [0, 15, 30, 45, 60, 240, 420, 600]


async def test_each_notifier_waits_for_the_lifetime_of_its_own_link(
    fake_redis: InMemoryRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(config.jwt, "VERIFICATION_TOKEN_EXPIRE_MINUTES", 70)
    monkeypatch.setattr(config.jwt, "RESET_PASSWORD_TOKEN_EXPIRE_MINUTES", 50)

    verification = get_verification_notifier(AsyncMock(), fake_redis)
    reset = get_reset_password_notifier(AsyncMock(), fake_redis)

    assert (verification.link_ttl_minutes, reset.link_ttl_minutes) == (70, 50)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task", "throttle_message", "log_label", "throttle_namespace"), NOTIFIER_CONFIGS
)
async def test_email_notifier_cleans_throttle_key_when_queueing_fails(
    task: object,
    throttle_message: str,
    log_label: str,
    throttle_namespace: str,
    fake_redis: InMemoryRedis,
    fake_uow: FakeUnitOfWork,
) -> None:
    dispatcher = AsyncMock()
    dispatcher.enqueue_transactional.side_effect = RuntimeError("outbox insert failed")
    notifier = build_notifier(dispatcher, fake_redis, task, throttle_message, log_label)
    user = build_user(email="user@example.com")
    throttle_key = build_throttle_key(throttle_namespace, user.email)

    with pytest.raises(RuntimeError, match="outbox insert failed"):
        await notifier.send(uow=fake_uow, user=user, throttle_key=throttle_key)

    assert await fake_redis.exists(throttle_key) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task", "throttle_message", "log_label", "throttle_namespace"), NOTIFIER_CONFIGS
)
async def test_release_throttle_deletes_key(
    task: object,
    throttle_message: str,
    log_label: str,
    throttle_namespace: str,
    fake_redis: InMemoryRedis,
) -> None:
    notifier = build_notifier(
        AsyncMock(), fake_redis, task, throttle_message, log_label
    )
    throttle_key = build_throttle_key(throttle_namespace, "user@example.com")
    slot = ThrottleSlot(throttle_key, "owner")
    await fake_redis.zadd(slot.key, {slot.owner: 1})

    await notifier.release_throttle(slot)

    assert await fake_redis.exists(throttle_key) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task", "throttle_message", "log_label", "throttle_namespace"), NOTIFIER_CONFIGS
)
async def test_release_throttle_swallows_redis_errors(
    task: object,
    throttle_message: str,
    log_label: str,
    throttle_namespace: str,
) -> None:
    redis_client = AsyncMock()
    redis_client.zrem.side_effect = ConnectionError("redis down")
    notifier = build_notifier(
        AsyncMock(), redis_client, task, throttle_message, log_label
    )

    await notifier.release_throttle(ThrottleSlot("any-key", "owner"))

    redis_client.zrem.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_queued_task_carries_the_slot_the_send_answers(
    fake_redis: InMemoryRedis,
    fake_uow: FakeUnitOfWork,
) -> None:
    dispatcher = AsyncMock()
    notifier = build_notifier(
        dispatcher, fake_redis, send_verification_email_task, "throttled", "log"
    )

    slot = await notifier.send(
        uow=fake_uow, user=build_user(email="user@example.com"), throttle_key="slot"
    )

    assert slot is not None
    assert await fake_redis.zrange("slot", 0, -1) == [slot.owner]
    assert dispatcher.enqueue_transactional.await_args.kwargs == {
        "throttle_key": "slot",
        "throttle_owner": slot.owner,
    }


async def test_a_failed_queueing_logs_no_row(
    fake_redis: InMemoryRedis,
    fake_uow: FakeUnitOfWork,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The outbox row holds the address and the link, and a driver error quotes it."""
    dispatcher = AsyncMock()
    dispatcher.enqueue_transactional.side_effect = IntegrityError(
        "INSERT", None, Exception("Failing row contains (user@example.com)")
    )
    notifier = build_notifier(
        dispatcher, fake_redis, send_verification_email_task, "throttled", "log"
    )

    with (
        capture_logger(caplog, email_notifier_logger),
        pytest.raises(IntegrityError),
    ):
        await notifier.send(
            uow=fake_uow, user=build_user(email="user@example.com"), throttle_key=None
        )

    assert "IntegrityError driver=Exception" in caplog.text
    assert "user@example.com" not in caplog.text


async def test_a_cancelled_request_is_not_logged_as_a_failure(
    fake_redis: InMemoryRedis,
    fake_uow: FakeUnitOfWork,
    caplog: pytest.LogCaptureFixture,
) -> None:
    dispatcher = AsyncMock()
    dispatcher.enqueue_transactional.side_effect = asyncio.CancelledError
    notifier = build_notifier(
        dispatcher, fake_redis, send_verification_email_task, "throttled", "log"
    )

    with (
        capture_logger(caplog, email_notifier_logger),
        pytest.raises(asyncio.CancelledError),
    ):
        await notifier.send(uow=fake_uow, user=build_user(), throttle_key="slot")

    assert caplog.records == []


async def test_a_request_cancelled_while_queueing_releases_the_slot(
    fake_redis: InMemoryRedis,
    fake_uow: FakeUnitOfWork,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation may be delivered again while the release waits for Redis, and
    a lost release keeps the address waiting for a mail nobody queued."""
    queueing, releasing, redis_answers = (asyncio.Event() for _ in range(3))
    remove = fake_redis.zrem

    async def hang(*_: object, **__: object) -> None:
        queueing.set()
        await asyncio.Event().wait()

    async def slow_remove(*args: str) -> int:
        releasing.set()
        await redis_answers.wait()
        return await remove(*args)

    dispatcher = AsyncMock()
    dispatcher.enqueue_transactional.side_effect = hang
    monkeypatch.setattr(fake_redis, "zrem", slow_remove)
    notifier = build_notifier(
        dispatcher, fake_redis, send_verification_email_task, "throttled", "log"
    )

    sending = asyncio.create_task(
        notifier.send(uow=fake_uow, user=build_user(), throttle_key="slot")
    )
    await queueing.wait()
    sending.cancel()
    await asyncio.wait_for(releasing.wait(), 5)
    sending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await sending
    assert await fake_redis.exists("slot") == 1
    redis_answers.set()
    for _ in range(5):
        await asyncio.sleep(0)

    assert await fake_redis.exists("slot") == 0
