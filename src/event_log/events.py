from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar
from uuid import UUID

from pydantic import ConfigDict

from src.core.schemas import Base
from src.event_log.actor import Actor
from src.event_log.enums import ObjectType

# A column of its own in the journal.
_PAYLOAD_EXCLUDED_FIELDS = {"object_id"}


class DomainEvent(Base):
    """One logged action. Subclass fields become the row's payload.

    A module declares its events in `<module>/events.py`; `code` is stored in
    `event_logs.event_type` and starts with that module's name. The payload outlives
    the entity and nothing prunes it, so it holds only what is safe to keep.
    """

    model_config = ConfigDict(use_enum_values=False)

    code: ClassVar[str]
    object_type: ClassVar[ObjectType | None] = None
    # False for an occurrence that is nobody's action (a reminder coming due):
    # subscribers get it, the journal not.
    journaled: ClassVar[bool] = True

    object_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class PublishedEvent:
    """One occurrence of a `DomainEvent`. `id` names it everywhere: the journal row's
    id, a subscriber's dedupe key."""

    id: UUID
    actor: Actor
    event: DomainEvent
    occurred_at: datetime

    def payload(self) -> dict[str, Any]:
        return self.event.model_dump(mode="json", exclude=_PAYLOAD_EXCLUDED_FIELDS)
