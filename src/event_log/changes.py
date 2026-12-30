from typing import Any

# Substrings, so `refresh_token` and `otp_secret` are left out too: an audit row
# outlives the account it describes.
_NEVER_LOGGED_MARKERS = ("password", "token", "secret", "api_key", "apikey")


def _is_secret(field: str) -> bool:
    lowered = field.lower()
    return any(marker in lowered for marker in _NEVER_LOGGED_MARKERS)


def changed_fields(
    instance: object, update_data: dict[str, Any]
) -> dict[str, tuple[Any, Any]]:
    """Pair each field's stored value with the one about to replace it.

    Call it before the repository `update()`, which overwrites the loaded values.
    Unchanged, unknown and secret fields are left out.
    """
    changes: dict[str, tuple[Any, Any]] = {}
    for field, new_value in update_data.items():
        if _is_secret(field) or not hasattr(instance, field):
            continue
        old_value = getattr(instance, field)
        if old_value != new_value:
            changes[field] = (old_value, new_value)
    return changes
