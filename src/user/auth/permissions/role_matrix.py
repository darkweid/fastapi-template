from src.user.auth.permissions.enum import Permission
from src.user.enums import UserRole


def has_permission(role: UserRole, permission: Permission) -> bool:
    """Single RBAC lookup for every guard: the role grants the permission or not."""
    return permission in ROLE_PERMISSIONS.get(role, set())


ROLE_PERMISSIONS: dict[UserRole, set[Permission]] = {
    # Admin holds every permission by definition, including any added later:
    # a hand-kept copy of the enum would silently fall behind the next member.
    UserRole.ADMIN: set(Permission),
    UserRole.EDITOR: {Permission.VIEW_USERS},
    # The role a new account gets: whoever registers holds what stands here.
    UserRole.VIEWER: set(),
}
