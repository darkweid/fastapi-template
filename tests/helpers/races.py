"""Forcing an interleaving: one side waits at a known point, or on a row lock
PostgreSQL itself reports."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.database.base import Base

WAIT_SECONDS = 10


class Pause:
    """Wraps a coroutine function: signals arrival, then waits for release."""

    def __init__(self, target: Callable[..., Awaitable[Any]], *, after: bool) -> None:
        self._target = target
        self._after = after
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, *args: Any, **kwargs: Any) -> Any:
        result = await self._target(*args, **kwargs) if self._after else None
        self.reached.set()
        await asyncio.wait_for(self.release.wait(), WAIT_SECONDS)
        return result if self._after else await self._target(*args, **kwargs)


def pause(
    monkeypatch: pytest.MonkeyPatch, module: Any, name: str, *, after: bool
) -> Pause:
    paused = Pause(getattr(module, name), after=after)
    monkeypatch.setattr(module, name, paused)
    return paused


async def wait_for_lock_wait(engine: AsyncEngine, table: str) -> None:
    """Returns once some backend waits on a lock in a statement naming `table`."""
    async with asyncio.timeout(WAIT_SECONDS), engine.connect() as connection:
        while True:
            waiting = await connection.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() "
                    "AND wait_event_type = 'Lock' AND query ILIKE :statement"
                ),
                {"statement": f"%{table}%"},
            )
            await connection.rollback()
            if waiting:
                return
            await asyncio.sleep(0.01)


async def write_behind_a_change(
    engine: AsyncEngine,
    row: Base,
    change: dict[str, Any],
    write: Callable[[AsyncSession], Awaitable[Any]],
) -> Any:
    """The result of `write`, forced to wait for `change` to `row` to commit.

    Another session holds the row with the change uncommitted; it commits once
    PostgreSQL reports `write` waiting for the lock. The session `write` gets has
    already loaded the old row, so a read that kept stale values shows too.
    """
    model: Any = type(row)
    row_id = row.id  # type: ignore[attr-defined]
    async with (
        AsyncSession(engine, expire_on_commit=False) as holder,
        AsyncSession(engine, expire_on_commit=False) as session,
    ):
        # Held in a name: the session's identity map keeps only weak references.
        stale = await session.get(model, row_id)
        assert stale is not None
        await session.commit()
        await holder.execute(update(model).where(model.id == row_id).values(**change))
        writing = asyncio.ensure_future(write(session))
        try:
            await wait_for_lock_wait(engine, model.__tablename__)
        finally:
            await holder.commit()
            await asyncio.wait([writing])
        return await writing
