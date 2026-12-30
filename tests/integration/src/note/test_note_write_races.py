"""A note write against a change to the note committed while it waits for the lock."""

from collections.abc import AsyncGenerator
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from src.core.database.uow import ApplicationUnitOfWork
from src.core.errors.exceptions import InstanceNotFoundException
from src.event_log.actor import Actor
from src.event_log.models import EventLog
from src.note.models import Note
from src.note.schemas import NoteUpdateModel
from src.note.usecases.delete_note import DeleteNoteUseCase
from src.note.usecases.update_note import UpdateNoteUseCase
from src.user.models import User
from tests.factories.user_factory import build_user
from tests.helpers.races import write_behind_a_change

pytestmark = pytest.mark.asyncio(loop_scope="session")


class Race:
    def __init__(self, engine: AsyncEngine, owner: User, heir: User, note: Note):
        self.engine = engine
        self.owner = owner
        self.heir = heir
        self.note = note
        self.actor = Actor.user(owner.id)

    async def stored(self) -> Note:
        async with AsyncSession(self.engine) as session:
            return await session.get_one(Note, self.note.id)

    async def events(self) -> list[str]:
        async with AsyncSession(self.engine) as session:
            rows = await session.scalars(
                select(EventLog.event_type).where(EventLog.object_id == self.note.id)
            )
            return list(rows)


@pytest_asyncio.fixture(loop_scope="session")
async def race(integration_engine: AsyncEngine) -> AsyncGenerator[Race]:
    owner, heir = (
        build_user(email=f"{uuid4().hex}@example.com", username=uuid4().hex)
        for _ in range(2)
    )
    async with AsyncSession(integration_engine, expire_on_commit=False) as session:
        session.add_all([owner, heir])
        await session.flush()
        note = Note(title="Old", content="", owner_id=owner.id)
        session.add(note)
        await session.commit()
    yield Race(integration_engine, owner, heir, note)
    async with AsyncSession(integration_engine) as session:
        await session.execute(delete(EventLog).where(EventLog.object_id == note.id))
        # Their notes go by the foreign key's cascade.
        await session.execute(delete(User).where(User.id.in_([owner.id, heir.id])))
        await session.commit()


async def test_a_note_update_records_what_it_changed_on_the_locked_row(
    race: Race,
) -> None:
    """Both writers set one title; the second changed nothing and records nothing."""
    result = await write_behind_a_change(
        race.engine,
        race.note,
        {"title": "New"},
        lambda session: UpdateNoteUseCase(ApplicationUnitOfWork(session)).execute(
            race.note.id, NoteUpdateModel(title="New"), race.owner, race.actor
        ),
    )

    assert result.title == "New"
    assert await race.events() == []


async def test_a_note_update_keeps_the_fields_it_does_not_send(race: Race) -> None:
    result = await write_behind_a_change(
        race.engine,
        race.note,
        {"content": "Written meanwhile"},
        lambda session: UpdateNoteUseCase(ApplicationUnitOfWork(session)).execute(
            race.note.id, NoteUpdateModel(title="New"), race.owner, race.actor
        ),
    )

    assert (result.title, result.content) == ("New", "Written meanwhile")


async def test_a_note_update_is_refused_once_the_note_changed_hands(
    race: Race,
) -> None:
    with pytest.raises(InstanceNotFoundException):
        await write_behind_a_change(
            race.engine,
            race.note,
            {"owner_id": race.heir.id},
            lambda session: UpdateNoteUseCase(ApplicationUnitOfWork(session)).execute(
                race.note.id, NoteUpdateModel(title="New"), race.owner, race.actor
            ),
        )

    assert (await race.stored()).title == "Old"


async def test_a_note_delete_is_refused_once_the_note_changed_hands(
    race: Race,
) -> None:
    with pytest.raises(InstanceNotFoundException):
        await write_behind_a_change(
            race.engine,
            race.note,
            {"owner_id": race.heir.id},
            lambda session: DeleteNoteUseCase(ApplicationUnitOfWork(session)).execute(
                race.note.id, race.owner, race.actor
            ),
        )

    assert (await race.stored()).is_deleted is False
    assert await race.events() == []
