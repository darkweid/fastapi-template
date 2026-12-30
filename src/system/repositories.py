from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


class SystemRepository:
    """The SQL of the health probes. Bound to no model, so not a BaseRepository."""

    async def ping(self, session: AsyncSession) -> None:
        """Raises when the database does not answer."""
        await session.execute(text("SELECT 1"))
