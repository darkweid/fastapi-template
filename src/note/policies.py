from uuid import UUID

from src.core.errors.exceptions import InstanceNotFoundException
from src.user.auth.permissions.enum import Permission
from src.user.auth.permissions.role_matrix import has_permission
from src.user.enums import UserRole


def _ensure_note_access(
    owner_id: UUID, user_id: UUID, role: UserRole, permission: Permission
) -> None:
    """A foreign note answers as a missing one."""
    if owner_id != user_id and not has_permission(role, permission):
        raise InstanceNotFoundException("Note not found.")


def ensure_note_view_access(owner_id: UUID, user_id: UUID, role: UserRole) -> None:
    _ensure_note_access(owner_id, user_id, role, Permission.VIEW_NOTES)


def ensure_note_manage_access(owner_id: UUID, user_id: UUID, role: UserRole) -> None:
    _ensure_note_access(owner_id, user_id, role, Permission.MANAGE_NOTES)
