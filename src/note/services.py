from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from src.core.services import BaseService
from src.note.models import Note
from src.note.policies import ensure_note_view_access
from src.note.repositories import NoteRepository
from src.note.schemas import NoteViewModel
from src.user.models import User


class NoteService(BaseService[Note, NoteRepository, NoteViewModel]):
    def __init__(
        self,
        repository: NoteRepository,
        session: AsyncSession,
    ):
        super().__init__(repository, session, response_schema=NoteViewModel)

    async def get_visible(self, note_id: UUID, user: User) -> Note:
        """The note, if `user` may read it; a foreign note answers as a missing one."""
        note = await self.get_single_or_404(id=note_id)
        ensure_note_view_access(note.owner_id, user.id, user.role)
        return note
