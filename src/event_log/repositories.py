import sentry_sdk
from sqlalchemy.exc import (
    DBAPIError,
    SQLAlchemyError,
    TimeoutError as PoolTimeoutError,
)
from sqlalchemy.ext.asyncio import AsyncSession

from loggers import get_logger
from src.core.database.repositories import BaseRepository
from src.core.errors.describe import is_database_outage, scrub
from src.event_log.events import PublishedEvent
from src.event_log.models import EventLog

logger = get_logger(__name__)


class EventLogRepository(BaseRepository[EventLog]):
    model = EventLog
    sortable_fields = ("created_at",)
    # A field name; `ListQuery` supplies the descending order.
    default_order_by = "created_at"

    async def record(self, session: AsyncSession, published: PublishedEvent) -> None:
        """Append one row, and never let that failure become the caller's, short of an
        unreachable database.

        The caller's pending changes are flushed first, outside the SAVEPOINT:
        `begin_nested()` flushes too, and a constraint violation of the action
        itself would be swallowed as a logging failure.
        """
        await session.flush()
        event = published.event
        try:
            async with session.begin_nested():
                session.add(
                    EventLog(
                        id=published.id,
                        actor_type=published.actor.actor_type,
                        actor_id=published.actor.actor_id,
                        object_type=event.object_type,
                        object_id=event.object_id,
                        event_type=event.code,
                        payload=published.payload(),
                        ip_address=published.actor.ip,
                        created_at=published.occurred_at,
                    )
                )
        except SQLAlchemyError as error:
            # The caller's transaction is gone as well, and going on would end
            # in a PendingRollbackError that hides the cause. 57P04 (the
            # database was dropped) is no outage, yet its connection is gone
            # too.
            if isinstance(error, (DBAPIError, PoolTimeoutError)) and (
                getattr(error, "connection_invalidated", False)
                or is_database_outage(error)
            ):
                raise
            # An audit row is not worth failing its action: the SAVEPOINT undoes
            # only the INSERT. A driver error quotes the row, so only a scrubbed
            # copy leaves.
            failure = scrub(error)
            logger.error("[EventLog] Failed to record %s", event.code, exc_info=failure)
            sentry_sdk.capture_exception(failure)
