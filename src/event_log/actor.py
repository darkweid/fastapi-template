from typing import Self
from uuid import UUID

from pydantic import ConfigDict

from src.core.schemas import Base
from src.event_log.enums import ActorType


class Actor(Base):
    """Who performed the action, as the log stores it.

    Built only through the named constructors, so one realm's type is never paired
    with another realm's id.
    """

    model_config = ConfigDict(frozen=True, use_enum_values=False)

    actor_type: ActorType
    actor_id: UUID | None = None
    # Only from `get_client_ip(request)`, never from a header a caller controls.
    ip: str | None = None

    @classmethod
    def user(cls, user_id: UUID, ip: str | None = None) -> Self:
        return cls(actor_type=ActorType.USER, actor_id=user_id, ip=ip)

    @classmethod
    def system(cls) -> Self:
        """A scheduled task or a migration: no account, no address."""
        return cls(actor_type=ActorType.SYSTEM)

    @classmethod
    def anonymous(cls, ip: str | None = None) -> Self:
        """A caller who is not signed in: a failed sign-in, a public form."""
        return cls(actor_type=ActorType.ANONYMOUS, ip=ip)
