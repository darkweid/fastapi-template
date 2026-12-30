from uuid import UUID

from src.core.auth.errors import RefreshTokenReuseError
from src.core.database.session import async_session
from src.core.database.uow import ApplicationUnitOfWork
from src.event_log.actor import Actor
from src.user.events import UserRefreshReuseDetected


async def record_refresh_reuse(error: RefreshTokenReuseError, ip: str | None) -> None:
    """The user realm's `on_refresh_reuse`.

    It opens a session of its own: the reuse is usually found by the rate limiter,
    which has none, and the request is about to fail.
    """
    async with async_session() as session:
        async with ApplicationUnitOfWork(session) as uow:
            # The token proves the account, not which of its two holders
            # presented it.
            await uow.publish(
                Actor.anonymous(ip=ip),
                UserRefreshReuseDetected(
                    object_id=UUID(error.subject_id), session_id=error.session_id
                ),
            )
            await uow.commit()
