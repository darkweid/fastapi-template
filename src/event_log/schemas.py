from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import Field, IPvAnyAddress, field_validator

from src.core.pagination import SortableListQueryParams
from src.core.schemas import Base, NulFreeStr
from src.event_log.enums import ActorType, ObjectType


class EventLogViewModel(Base):
    id: UUID
    actor_type: ActorType
    # Bare identifiers: resolving them into names means a query per identity
    # store, and only the project knows how many it has.
    actor_id: UUID | None
    # Not `ObjectType`: a row outlives the type a project has since removed.
    object_type: str | None
    object_id: UUID | None
    event_type: str
    payload: dict[str, Any]
    ip_address: IPvAnyAddress | None
    created_at: datetime


class EventLogListParams(SortableListQueryParams):
    actor_type: ActorType | None = None
    actor_id: UUID | None = None
    object_type: ObjectType | None = None
    object_id: UUID | None = None
    # `event_logs.event_type` is a String(64).
    event_type: NulFreeStr | None = Field(default=None, max_length=64)

    @field_validator(
        "actor_type",
        "actor_id",
        "object_type",
        "object_id",
        "event_type",
        mode="before",
    )
    @classmethod
    def _blank_exact_filter_to_none(cls, value: Any) -> Any:
        # A form that submits every field sends `?actor_type=` for the empty
        # ones.
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    def to_filters(self) -> dict[str, Any]:
        """The exact-match filters that were set: a None would read as "column is null"."""
        return {
            field: value
            for field, value in (
                ("actor_type", self.actor_type),
                ("actor_id", self.actor_id),
                ("object_type", self.object_type),
                ("object_id", self.object_id),
                ("event_type", self.event_type),
            )
            if value is not None
        }
