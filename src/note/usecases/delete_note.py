from typing import Annotated
from uuid import UUID

from fastapi import Depends

from loggers import get_logger
from src.core.database.session import get_unit_of_work
from src.core.database.uow import ApplicationUnitOfWork
from src.core.errors.exceptions import InstanceNotFoundException
from src.event_log.actor import Actor
from src.note.events import NoteDeleted
from src.note.policies import ensure_note_manage_access
from src.user.models import User

logger = get_logger(__name__)


class DeleteNoteUseCase:
    """Soft-delete a note. One the caller may not manage answers as a missing one, or
    the endpoint would tell which ids exist."""

    def __init__(self, uow: ApplicationUnitOfWork) -> None:
        self.uow = uow

    async def execute(self, note_id: UUID, current_user: User, actor: Actor) -> None:
        async with self.uow as uow:
            note = await uow.notes.get_single(uow.session, for_update=True, id=note_id)
            if note is None:
                raise InstanceNotFoundException("Note not found.")
            ensure_note_manage_access(note.owner_id, current_user.id, current_user.role)

            deleted_note = await uow.notes.delete(uow.session, id=note_id)
            if deleted_note is None:
                raise InstanceNotFoundException("Note not found.")
            await uow.flush()
            await uow.publish(actor, NoteDeleted(object_id=note_id))
            await uow.commit()
            logger.debug(
                "[DeleteNote] note %s deleted by user %s.", note_id, current_user.id
            )


def get_delete_note_use_case(
    uow: Annotated[ApplicationUnitOfWork, Depends(get_unit_of_work)],
) -> DeleteNoteUseCase:
    return DeleteNoteUseCase(uow=uow)
