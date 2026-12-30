from src.user.auth.permissions.enum import Permission
from src.user.enums import UserRole


def has_permission(role: UserRole, permission: Permission) -> bool:
    return permission in ROLE_PERMISSIONS.get(role, set())


ROLE_PERMISSIONS: dict[UserRole, set[Permission]] = {
    # Every permission, including any added later.
    UserRole.ADMIN: set(Permission),
    UserRole.EDITOR: {Permission.VIEW_USERS},
    # The role a new account gets: whoever registers holds what stands here.
    UserRole.VIEWER: set(),
}
