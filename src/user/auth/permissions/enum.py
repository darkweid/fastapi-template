from enum import StrEnum


class Permission(StrEnum):
    VIEW_USERS = "view_users"
    VIEW_LOGS = "view_logs"
    VIEW_NOTES = "view_notes"
    MANAGE_NOTES = "manage_notes"
