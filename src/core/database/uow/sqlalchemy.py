from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Self, TypeVar

from sqlalchemy.ext.asyncio import AsyncSession

from loggers import get_logger
from src.core.database.repositories import BaseRepository
from src.core.errors.describe import scrub

RepositoryInstance = TypeVar("RepositoryInstance", bound=BaseRepository[Any])

logger = get_logger(__name__)

AfterCommitHook = Callable[[], Awaitable[None]]


class SQLAlchemyUnitOfWork:
    """Transaction boundary over an AsyncSession, shared by every UseCase.

    Always the top-level transaction. Leaving the context without commit() rolls
    back, after an error or not; any later `uow.*` call raises RuntimeError.
    """

    def __init__(self, session: AsyncSession):
        self._session = session
        self._is_completed = False
        self._after_commit_hooks: list[AfterCommitHook] = []

    async def __aenter__(self) -> Self:
        """Raises RuntimeError when the session is already in a transaction, which an
        earlier read autobegins, or when this unit is completed.

        A SAVEPOINT there would make `commit()` commit that outer transaction too.
        """
        self._ensure_not_completed()
        if self._session.in_transaction():
            raise RuntimeError(
                "UnitOfWork entered while the session is already in a "
                "transaction. Read through `detached_read` or move the read "
                "inside the UnitOfWork; a UnitOfWork is never nested."
            )
        await self._session.begin()
        self._session.info["uow_active"] = True
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Roll back on any exit without a prior commit()."""
        try:
            if not self._is_completed:
                if exc_type is None and self._has_pending_changes():
                    logger.warning(
                        "UnitOfWork exited cleanly without commit() while "
                        "changes were pending; rolling back."
                    )
                await self.rollback()
        finally:
            self._session.info.pop("uow_active", None)

    def _has_pending_changes(self) -> bool:
        # Flushed changes are not visible here, so silence proves nothing.
        return bool(self._session.dirty or self._session.new or self._session.deleted)

    def _ensure_not_completed(self) -> None:
        if self._is_completed:
            raise RuntimeError("This unit of work has already been completed")

    def add_after_commit_hook(self, hook: AfterCommitHook) -> None:
        self._ensure_not_completed()
        self._after_commit_hooks.append(hook)

    async def commit(self) -> None:
        self._ensure_not_completed()
        await self._session.commit()
        self._is_completed = True
        await self._run_after_commit_hooks()

    async def rollback(self) -> None:
        self._ensure_not_completed()
        await self._session.rollback()
        self._is_completed = True
        self._after_commit_hooks = []

    async def flush(self) -> None:
        self._ensure_not_completed()
        await self._session.flush()

    async def refresh(
        self,
        instance: Any,
        attribute_names: Sequence[str] | None = None,
        with_for_update: Any | None = None,
    ) -> None:
        self._ensure_not_completed()
        await self._session.refresh(
            instance,
            attribute_names=attribute_names,
            with_for_update=with_for_update,
        )

    async def _run_after_commit_hooks(self) -> None:
        hooks, self._after_commit_hooks = self._after_commit_hooks, []
        for hook in hooks:
            # The data is committed and the outbox sweeper guarantees delivery,
            # so a failed hook must not fail the request.
            try:
                await hook()
            except Exception as error:
                logger.error("After-commit hook failed", exc_info=scrub(error))

    @property
    def completed(self) -> bool:
        return self._is_completed

    @property
    def session(self) -> AsyncSession:
        self._ensure_not_completed()
        return self._session
