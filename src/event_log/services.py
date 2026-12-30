from sqlalchemy.ext.asyncio import AsyncSession

from src.core.services import BaseService
from src.event_log.models import EventLog
from src.event_log.repositories import EventLogRepository
from src.event_log.schemas import EventLogViewModel


class EventLogService(BaseService[EventLog, EventLogRepository, EventLogViewModel]):
    """The read side of the log. It is written through `EventLogRepository.record`,
    from inside the use case whose transaction the row belongs to."""

    def __init__(self, repository: EventLogRepository, session: AsyncSession) -> None:
        super().__init__(repository, session, response_schema=EventLogViewModel)
