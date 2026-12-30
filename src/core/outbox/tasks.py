from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Annotated, Literal, NamedTuple
from uuid import UUID

from redis.exceptions import RedisError
import sentry_sdk
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import TaskiqDepends
from taskiq.exceptions import SendTaskError

from loggers import get_logger
from src.core.database.uow import ApplicationUnitOfWork
from src.core.errors.describe import describe_error
from src.core.outbox.enums import OutboxMessageStatus
from src.core.outbox.models import OutboxMessage
from src.core.redis.outage import is_redis_outage
from src.core.utils.datetime_utils import get_utc_now
from taskiq_worker.broker import broker
from taskiq_worker.dependencies import get_tasks_session

logger = get_logger(__name__)

SWEEPER_BATCH_SIZE = 100
MAX_PUBLISH_ATTEMPTS = 10
PUBLISHED_RETENTION_DAYS = 7
# Longer than the published one: a FAILED row is the only copy of a message that
# was never delivered, and a person needs time to look at it. Not forever, because
# its arguments may hold addresses.
FAILED_RETENTION_DAYS = 30
PURGE_BATCH_SIZE = 1000
# How long a fresh row belongs to its own after-commit publish before the
# sweeper may take it. Far longer than a kiq plus one UPDATE ever takes, and
# short enough that a publish which did fail is retried within a sweep or two.
SWEEPER_GRACE = timedelta(seconds=60)


class UnregisteredTaskError(Exception):
    pass


class BatchOutcome(NamedTuple):
    published: int
    failed: int
    broker_unavailable: bool = False


def _is_broker_unavailable(error: BaseException) -> bool:
    """A broker that is away or refuses every write says nothing about the message:
    counting it toward MAX_PUBLISH_ATTEMPTS would move every pending row to FAILED
    during a ten-minute Redis outage, or a Redis that flaps for an hour."""
    if isinstance(error, RedisError):
        return is_redis_outage(error)
    return isinstance(error, (ConnectionError, TimeoutError))


def _report_failed_message(message: OutboxMessage) -> None:
    # The row exhausted its publish attempts and needs manual attention.
    logger.error(
        "Outbox message %s of task %s moved to FAILED", message.id, message.task_name
    )
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("outbox_message_id", str(message.id))
        scope.set_tag("task_name", message.task_name)
        sentry_sdk.capture_message("Outbox message moved to FAILED", level="error")


@broker.task(task_name="outbox_sweeper", schedule=[{"cron": "* * * * *"}])
async def outbox_sweeper(
    *,
    session: Annotated[AsyncSession, TaskiqDepends(get_tasks_session)],
) -> str:
    """Publish pending outbox rows whose after-commit publish did not happen."""
    published = 0
    failed = 0
    last_row: tuple[datetime, UUID] | None = None
    while True:
        uow: ApplicationUnitOfWork = ApplicationUnitOfWork(session)
        async with uow:
            batch = await uow.outbox.get_batch_for_publish(
                uow.session,
                limit=SWEEPER_BATCH_SIZE,
                min_age=SWEEPER_GRACE,
                after=last_row,
            )
            if batch:
                last_row = (batch[-1].created_at, batch[-1].id)
            outcome = await _publish_batch(uow, batch)
            await uow.commit()
        published += outcome.published
        failed += outcome.failed
        if outcome.broker_unavailable or len(batch) < SWEEPER_BATCH_SIZE:
            break
    if published or failed:
        logger.info("Outbox sweep: published %d, failed %d", published, failed)
    return f"Published {published}, failed {failed}."


async def _publish_batch(
    uow: ApplicationUnitOfWork, batch: Sequence[OutboxMessage]
) -> BatchOutcome:
    """
    Published inside the transaction on purpose: the row locks keep another sweep
    from publishing the same rows, and a commit that fails afterwards only
    republishes ids the worker deduplicates. The wait is bounded by the batch size
    and by the first unavailable-broker error, which ends the run.
    """
    published = 0
    failed = 0
    for message in batch:
        try:
            await _publish(message)
        except Exception as exc:
            # `kiq` wraps whatever the broker raised.
            error = (exc.__cause__ if isinstance(exc, SendTaskError) else None) or exc
            failed += 1
            if _is_broker_unavailable(error):
                await uow.outbox.mark_publish_failure(
                    uow.session,
                    message.id,
                    describe_error(error),
                    final=False,
                    count_attempt=False,
                )
                # The rest would wait out the same timeout, one message at a time.
                return BatchOutcome(published, failed, broker_unavailable=True)
            final = message.attempts + 1 >= MAX_PUBLISH_ATTEMPTS
            await uow.outbox.mark_publish_failure(
                uow.session, message.id, describe_error(error), final=final
            )
            if final:
                _report_failed_message(message)
            continue
        await uow.outbox.mark_published(uow.session, message.id)
        published += 1
    return BatchOutcome(published, failed)


async def _publish(message: OutboxMessage) -> None:
    task = broker.find_task(message.task_name)
    if task is None:
        # Not final: during a deploy the previous release's worker sweeps rows of
        # tasks only the new one knows.
        raise UnregisteredTaskError
    await task.kicker().with_task_id(str(message.id)).kiq(
        *message.args, **message.kwargs
    )


@broker.task(task_name="outbox_purge", schedule=[{"cron": "0 3 * * *"}])
async def outbox_purge(
    *,
    session: Annotated[AsyncSession, TaskiqDepends(get_tasks_session)],
) -> str:
    """Delete published and failed outbox rows older than their retention."""
    now = get_utc_now()
    published = await _purge_in_batches(
        session,
        OutboxMessageStatus.PUBLISHED,
        now - timedelta(days=PUBLISHED_RETENTION_DAYS),
    )
    failed = await _purge_in_batches(
        session,
        OutboxMessageStatus.FAILED,
        now - timedelta(days=FAILED_RETENTION_DAYS),
    )
    return f"Deleted {published} published, {failed} failed outbox messages."


async def _purge_in_batches(
    session: AsyncSession,
    status: Literal[OutboxMessageStatus.PUBLISHED, OutboxMessageStatus.FAILED],
    cutoff: datetime,
) -> int:
    total = 0
    while True:
        uow: ApplicationUnitOfWork = ApplicationUnitOfWork(session)
        async with uow:
            deleted = await uow.outbox.purge(
                uow.session, status, cutoff, limit=PURGE_BATCH_SIZE
            )
            await uow.commit()
        total += deleted
        # A short batch is the last one, or the rest is locked: the next run's.
        if deleted < PURGE_BATCH_SIZE:
            return total
