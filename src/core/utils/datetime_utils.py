from datetime import UTC, datetime


def get_utc_now() -> datetime:
    """The application clock. `created_at` and `updated_at` carry the database's time
    instead, so patching this function does not move them."""
    return datetime.now(UTC)


def ensure_aware_utc(dt: datetime) -> datetime:
    """A naive value is read as UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)
