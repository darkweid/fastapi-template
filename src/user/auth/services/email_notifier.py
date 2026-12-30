import asyncio
from contextlib import suppress
from datetime import datetime
from typing import Annotated, Any

from fastapi import Depends
from redis.asyncio import Redis
from taskiq.decor import AsyncTaskiqDecoratedTask

from loggers import get_logger
from src.core.auth.send_throttle import (
    ThrottleSlot,
    claim_send_slot,
    release_send_slot,
)
from src.core.database.uow import ApplicationUnitOfWork
from src.core.errors.describe import scrub
from src.core.errors.exceptions import InstanceProcessingException
from src.core.outbox.dependencies import get_task_dispatcher
from src.core.outbox.dispatcher import TaskDispatcher
from src.core.redis.dependencies import get_redis_client
from src.core.utils.security import mask_email
from src.main.config import config
from src.user.auth.tasks import (
    send_reset_password_email_task,
    send_verification_email_task,
)
from src.user.models import User

logger = get_logger(__name__)


class EmailNotifier:
    """
    Coordinates sending a one-time-token email (verification or password
    reset):
    - stores the email delivery in the outbox of the caller's transaction,
    - performs throttling through Redis.

    One instance is bound to one task/message pair via its constructor, so
    the same class backs both the verification and the reset-password flow.
    """

    def __init__(
        self,
        dispatcher: TaskDispatcher,
        redis_client: Redis,
        *,
        task: AsyncTaskiqDecoratedTask[Any, Any],
        throttle_message: str,
        log_label: str,
        link_ttl_minutes: int,
    ) -> None:
        self.dispatcher = dispatcher
        self.redis_client = redis_client
        self.task = task
        self.throttle_message = throttle_message
        self.log_label = log_label
        self.link_ttl_minutes = link_ttl_minutes

    async def _claim_throttle_slot(self, key: str) -> ThrottleSlot:
        slot = await claim_send_slot(
            key, self.redis_client, link_ttl_seconds=self.link_ttl_minutes * 60
        )
        if slot is None:
            raise InstanceProcessingException(self.throttle_message)
        return slot

    async def release_throttle(self, slot: ThrottleSlot) -> None:
        """Best-effort throttle release for flows that failed after setting it.

        The claim outlives a rolled-back transaction (Redis is not part of it),
        so a failed flow must take it back or the user waits out the interval
        without any email queued. A cancelled request must not cancel the release
        too, so it runs on in a task of its own.
        """
        await asyncio.shield(self._release(slot))

    async def _release(self, slot: ThrottleSlot) -> None:
        with suppress(Exception):
            await release_send_slot(slot, self.redis_client)

    async def send(
        self,
        *,
        uow: ApplicationUnitOfWork,
        user: User,
        throttle_key: str | None = None,
        requested_at: datetime | None = None,
    ) -> ThrottleSlot | None:
        """Queue the email and answer the throttle slot it claimed.

        A busy slot raises InstanceProcessingException and queues nothing. The
        caller releases the slot when anything after this fails, the commit
        included. Without a key nothing is claimed. `requested_at` goes only to a
        task that takes it.
        """
        slot = await self._claim_throttle_slot(throttle_key) if throttle_key else None
        request_time = (
            {"requested_at": requested_at.isoformat()} if requested_at else {}
        )
        try:
            await self.dispatcher.enqueue_transactional(
                uow,
                self.task,
                user.email,
                user.full_name,
                throttle_key=slot.key if slot else None,
                throttle_owner=slot.owner if slot else None,
                **request_time,
            )
        except BaseException as error:
            # The outbox insert failed or was cancelled with the transaction still
            # open: release the throttle so the user can retry immediately.
            if slot:
                await self.release_throttle(slot)
            logger.error(
                "Failed to enqueue %s email for %s",
                self.log_label,
                mask_email(user.email),
                exc_info=scrub(error),
            )
            raise
        return slot


def get_verification_notifier(
    dispatcher: Annotated[TaskDispatcher, Depends(get_task_dispatcher)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
) -> EmailNotifier:
    return EmailNotifier(
        dispatcher=dispatcher,
        redis_client=redis_client,
        task=send_verification_email_task,
        throttle_message="We've already sent you a verification email.",
        log_label="verification",
        link_ttl_minutes=config.jwt.VERIFICATION_TOKEN_EXPIRE_MINUTES,
    )


def get_reset_password_notifier(
    dispatcher: Annotated[TaskDispatcher, Depends(get_task_dispatcher)],
    redis_client: Annotated[Redis, Depends(get_redis_client)],
) -> EmailNotifier:
    return EmailNotifier(
        dispatcher=dispatcher,
        redis_client=redis_client,
        task=send_reset_password_email_task,
        throttle_message="We've already sent you a reset-password email.",
        log_label="password reset",
        link_ttl_minutes=config.jwt.RESET_PASSWORD_TOKEN_EXPIRE_MINUTES,
    )
