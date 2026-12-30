"""A write against a change to the same row committed while it waits for the lock."""

import asyncio
from collections.abc import AsyncGenerator
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.cache.memory_cache import InMemoryCache
from src.core.database.repositories import BaseRepository
from src.core.database.uow import ApplicationUnitOfWork
from src.event_log.actor import Actor
from src.event_log.models import EventLog
from src.user.models import User
from src.user.repositories import UserRepository
from src.user.schemas import UserProfileUpdateModel
from src.user.usecases.update_profile import UpdateUserProfileUseCase
from tests.factories.user_factory import build_user
from tests.helpers.races import WAIT_SECONDS, write_behind_a_change
from tests.integration.conftest import ScratchDatabase

pytestmark = pytest.mark.asyncio(loop_scope="session")


class HardDeleteUserRepository(BaseRepository[User]):
    model = User


def _user() -> User:
    return build_user(
        email=f"{uuid4().hex}@example.com", username=uuid4().hex, first_name="Old"
    )


async def _stored(engine: AsyncEngine, user: User) -> User | None:
    async with AsyncSession(engine) as session:
        return await session.get(User, user.id)


@pytest_asyncio.fixture(loop_scope="session")
async def user(integration_engine: AsyncEngine) -> AsyncGenerator[User]:
    stored = _user()
    async with AsyncSession(integration_engine, expire_on_commit=False) as session:
        session.add(stored)
        await session.commit()
    yield stored
    async with AsyncSession(integration_engine) as session:
        await session.execute(delete(EventLog).where(EventLog.object_id == stored.id))
        await session.execute(delete(User).where(User.id == stored.id))
        await session.commit()


async def test_a_profile_update_records_what_it_changed_on_the_locked_row(
    integration_engine: AsyncEngine, user: User, cache: InMemoryCache
) -> None:
    """Both writers set one name; the second changed nothing and records nothing."""
    result = await write_behind_a_change(
        integration_engine,
        user,
        {"first_name": "Grace"},
        lambda session: UpdateUserProfileUseCase(
            ApplicationUnitOfWork(session), cache
        ).execute(
            UserProfileUpdateModel(first_name="Grace"), user.id, Actor.user(user.id)
        ),
    )

    assert result.first_name == "Grace"
    async with AsyncSession(integration_engine) as session:
        events = await session.scalars(
            select(EventLog.event_type).where(EventLog.object_id == user.id)
        )
        assert list(events) == []


async def test_a_repository_update_writes_nothing_its_filters_no_longer_match(
    integration_engine: AsyncEngine, user: User
) -> None:
    async def write(session: AsyncSession) -> User | None:
        async with session.begin():
            return await UserRepository().update(
                session, {"first_name": "New"}, id=user.id, is_active=True
            )

    change = {"is_active": False}
    assert await write_behind_a_change(integration_engine, user, change, write) is None
    stored = await _stored(integration_engine, user)
    assert stored is not None and stored.first_name == "Old"


async def test_a_repository_update_restores_a_value_changed_meanwhile(
    integration_engine: AsyncEngine, user: User
) -> None:
    """The session still holds "Old": assigning it to a stale instance is no
    change, so no UPDATE would be sent and the caller's write would be lost."""

    async def write(session: AsyncSession) -> None:
        async with session.begin():
            await UserRepository().update(session, {"first_name": "Old"}, id=user.id)

    await write_behind_a_change(
        integration_engine, user, {"first_name": "Meanwhile"}, write
    )

    stored = await _stored(integration_engine, user)
    assert stored is not None and stored.first_name == "Old"


@pytest.mark.parametrize(
    "repository", [UserRepository(), HardDeleteUserRepository()], ids=["soft", "hard"]
)
async def test_a_repository_delete_deletes_nothing_its_filters_no_longer_match(
    integration_engine: AsyncEngine, user: User, repository: BaseRepository[User]
) -> None:
    async def write(session: AsyncSession) -> User | None:
        async with session.begin():
            return await repository.delete(session, id=user.id, is_active=True)

    change = {"is_active": False}
    assert await write_behind_a_change(integration_engine, user, change, write) is None
    stored = await _stored(integration_engine, user)
    assert stored is not None and stored.is_deleted is False


@pytest.mark.parametrize("read", ["get_single", "get_list"])
async def test_a_locked_read_returns_what_the_lock_returned(
    integration_engine: AsyncEngine, user: User, read: str
) -> None:
    async def locked_name(session: AsyncSession) -> str:
        async with session.begin():
            found = await getattr(UserRepository(), read)(
                session, for_update=True, id=user.id
            )
            row: User = found[0] if read == "get_list" else found
            return row.first_name

    change = {"first_name": "Meanwhile"}
    assert (
        await write_behind_a_change(integration_engine, user, change, locked_name)
        == "Meanwhile"
    )


@pytest.mark.parametrize("write", ["update", "soft-delete", "locked-read"])
async def test_transactions_that_inserted_children_can_both_write_the_parent(
    scratch_database: ScratchDatabase, write: str
) -> None:
    """Each insert holds KEY SHARE on the owner. A lock stronger than the write
    needs waits for the other transaction's, and the two deadlock.

    The child table is made here: the application's own ones may all go."""
    owner = _user()
    engine = scratch_database.engine
    async with AsyncSession(engine, expire_on_commit=False) as session:
        session.add(owner)
        await session.execute(
            text("CREATE TABLE children (owner_id uuid REFERENCES users (id))")
        )
        await session.commit()
    users = UserRepository()
    both_inserted = asyncio.Barrier(2)

    async def transaction(name: str) -> User | None:
        async with AsyncSession(engine) as session, session.begin():
            await session.execute(
                text("INSERT INTO children VALUES (:owner_id)"), {"owner_id": owner.id}
            )
            await both_inserted.wait()
            if write == "locked-read":
                return await users.get_single(session, for_update=True, id=owner.id)
            if write == "update":
                return await users.update(session, {"first_name": name}, id=owner.id)
            return await users.delete(session, id=owner.id)

    async with asyncio.timeout(WAIT_SECONDS):
        results = await asyncio.gather(transaction("first"), transaction("second"))

    # The second soft delete waits, then finds no active row.
    assert results.count(None) == (1 if write == "soft-delete" else 0)
    async with engine.connect() as connection:
        assert await connection.scalar(text("SELECT count(*) FROM children")) == 2
