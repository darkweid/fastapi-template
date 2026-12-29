from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import IntegrityError

from src.core.errors.exceptions import InstanceProcessingException
from src.core.utils.datetime_utils import get_utc_now
from src.core.utils.security import build_throttle_key
from src.user.auth.services.email_notifier import (
    EmailNotifier,
    ThrottleSlot,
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
    await fake_redis.set(throttle_key, "1", ex=60)

    with pytest.raises(InstanceProcessingException, match=throttle_message):
        await notifier.send(uow=fake_uow, user=user, throttle_key=throttle_key)


@pytest.mark.asyncio
async def test_email_notifier_claims_the_throttle_slot_without_reading_it(
    fake_redis: InMemoryRedis,
    fake_uow: FakeUnitOfWork,
) -> None:
    """Reading the key and then writing it lets two resends both find it absent.

    The claim has to be one SET NX, so a separate read of the throttle key is
    the shape of the bug rather than a detail of it.
    """
    notifier = build_notifier(
        AsyncMock(), fake_redis, send_verification_email_task, "throttled", "log"
    )
    user = build_user(email="user@example.com")
    throttle_key = build_throttle_key("resend_verification", user.email)
    get_spy = AsyncMock(wraps=fake_redis.get)
    fake_redis.get = get_spy  # type: ignore[method-assign]

    await notifier.send(uow=fake_uow, user=user, throttle_key=throttle_key)

    get_spy.assert_not_awaited()
    assert await fake_redis.exists(throttle_key) == 1
    with pytest.raises(InstanceProcessingException):
        await notifier.send(uow=fake_uow, user=user, throttle_key=throttle_key)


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
    await fake_redis.set(slot.key, slot.owner, ex=60)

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
    redis_client.eval.side_effect = ConnectionError("redis down")
    notifier = build_notifier(
        AsyncMock(), redis_client, task, throttle_message, log_label
    )

    await notifier.release_throttle(ThrottleSlot("any-key", "owner"))

    redis_client.eval.assert_awaited_once()


@pytest.mark.asyncio
async def test_release_throttle_leaves_a_slot_claimed_by_a_newer_send(
    fake_redis: InMemoryRedis,
) -> None:
    """The slot expires in a minute while a commit can take longer to fail: by
    then the window belongs to another send, and dropping it uncaps the address."""
    notifier = build_notifier(
        AsyncMock(), fake_redis, send_verification_email_task, "throttled", "log"
    )
    await fake_redis.set("slot", "newer-owner", ex=60)

    await notifier.release_throttle(ThrottleSlot("slot", "older-owner"))

    assert await fake_redis.get("slot") == "newer-owner"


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
    assert await fake_redis.get("slot") == slot.owner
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
