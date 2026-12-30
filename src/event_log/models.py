from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, Enum as SQLEnum, Index, String, func
from sqlalchemy.dialects.postgresql import INET, JSONB, UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from src.core.database.base import Base
from src.core.database.mixins import UUID7IDMixin
from src.event_log.enums import ActorType


class EventLog(Base, UUID7IDMixin):
    """An append-only record of one action.

    Rows are never rewritten or removed, so they outlive the account they describe.
    No foreign key onto this table and no unique constraint: both would block
    partitioning by `created_at` later.
    """

    __tablename__ = "event_logs"
    # Named by hand: the naming convention covers one column only. The trailing
    # pair is the order `ListQuery` reads; without it the planner sorts the
    # whole table.
    __table_args__ = (
        Index("ix_event_logs_actor", "actor_type", "actor_id", "created_at", "id"),
        Index("ix_event_logs_object", "object_type", "object_id", "created_at", "id"),
        Index("ix_event_logs_event_type", "event_type", "created_at", "id"),
        Index("ix_event_logs_created_at", "created_at", "id"),
    )

    actor_type: Mapped[ActorType] = mapped_column(SQLEnum(ActorType))
    actor_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    # Strings: both gain members with every feature, and a database enum would
    # turn each into a migration.
    object_type: Mapped[str | None] = mapped_column(String(64), nullable=True)
    object_id: Mapped[UUID | None] = mapped_column(PG_UUID(as_uuid=True), nullable=True)
    event_type: Mapped[str] = mapped_column(String(64))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, nullable=False)
    ip_address: Mapped[str | None] = mapped_column(INET, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now()
    )

    def __repr__(self) -> str:
        return f"<EventLog id={self.id} event_type={self.event_type}>"
