from src.user.auth.permissions.enum import Permission
from src.user.auth.permissions.role_matrix import ROLE_PERMISSIONS, has_permission
from src.user.enums import UserRole
from src.user.models import User


def test_has_permission_true_for_granted_permission() -> None:
    assert has_permission(UserRole.ADMIN, Permission.VIEW_USERS) is True


def test_has_permission_false_for_missing_permission() -> None:
    assert has_permission(UserRole.VIEWER, Permission.VIEW_USERS) is False


def test_has_permission_false_for_role_without_grants() -> None:
    unknown_role = "ghost-role"
    assert unknown_role not in ROLE_PERMISSIONS
    assert has_permission(unknown_role, Permission.VIEW_USERS) is False  # type: ignore[arg-type]


def test_has_permission_matches_role_matrix_for_every_pair() -> None:
    for role, granted in ROLE_PERMISSIONS.items():
        for permission in Permission:
            assert has_permission(role, permission) is (permission in granted)


def test_a_new_account_holds_no_permission() -> None:
    """Anyone may register, so a grant to the default role is a grant to everyone."""
    default_role = User.__table__.c.role.default.arg

    assert {p for p in Permission if has_permission(default_role, p)} == set()
