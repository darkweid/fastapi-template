from enum import StrEnum


class UserRole(StrEnum):
    ADMIN = "admin"  # Full system access
    EDITOR = "editor"  # Reads what ROLE_PERMISSIONS grants beyond its own data
    VIEWER = "viewer"  # The default: its own data and nothing else

    @classmethod
    def values(cls) -> set[str]:
        return {item.value for item in cls.__members__.values()}
