from typing import Any
from unittest.mock import AsyncMock

from src.user.models import User
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession, FakeUnitOfWork


class FakeUsersRepository:
    """`UserRepository` over a list, with its filters applied.

    The first row is somebody else's, so a query that lost its filter finds the
    wrong account. The methods are mocks, for assertions and a `side_effect` that
    plays a concurrent change.
    """

    def __init__(self, *users: User) -> None:
        self.stranger = build_user(email="stranger@example.com", username="stranger")
        self.rows = [self.stranger, *users]
        self.get_single = AsyncMock(side_effect=self._get_single)
        self.create = AsyncMock(side_effect=self._create)
        self.update = AsyncMock(side_effect=self._update)

    def _find(self, filters: dict[str, Any]) -> User | None:
        active = [row for row in self.rows if not row.is_deleted]
        return next(
            (
                row
                for row in active
                if all(getattr(row, name) == value for name, value in filters.items())
            ),
            None,
        )

    async def _get_single(
        self,
        session: Any,
        *,
        eager: Any = None,
        for_update: bool = False,
        **filters: Any,
    ) -> User | None:
        return self._find(filters)

    async def _create(self, session: Any, data: dict[str, Any]) -> User:
        user = User(**data)
        session.add(user)
        self.rows.append(user)
        return user

    async def _update(
        self, session: Any, data: dict[str, Any], **filters: Any
    ) -> User | None:
        if not filters:
            raise ValueError("At least one filter must be provided for update/delete")
        user = self._find(filters)
        if user is not None:
            for name, value in data.items():
                setattr(user, name, value)
        return user


def users_uow(
    session: FakeAsyncSession, users_repo: FakeUsersRepository
) -> FakeUnitOfWork:
    return FakeUnitOfWork(session=session, repositories={"users": users_repo})
