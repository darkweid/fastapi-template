import hashlib
import math

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database.bounded_connection import BoundedConnection

_UINT64_MAX = 2**64
_INT64_MAX = 2**63
# statement_timeout is an int in milliseconds; PostgreSQL refuses anything
# above.
_STATEMENT_TIMEOUT_MAX_MS = 2**31 - 1


def _string_to_int64(key: str) -> int:
    digest = hashlib.sha256(key.encode("utf-8")).digest()
    value = int.from_bytes(digest[:8], "big", signed=False)
    if value >= _INT64_MAX:
        return value - _UINT64_MAX
    return value


async def advisory_xact_lock(session: AsyncSession, key: str) -> None:
    """Held until the surrounding transaction ends."""
    if not session.in_transaction():
        raise RuntimeError("advisory_xact_lock requires an active transaction")
    lock_key = _string_to_int64(key)
    await session.execute(select(func.pg_advisory_xact_lock(lock_key)))


async def try_advisory_xact_lock(session: AsyncSession, key: str) -> bool:
    """False when another transaction holds the lock."""
    if not session.in_transaction():
        raise RuntimeError("try_advisory_xact_lock requires an active transaction")
    lock_key = _string_to_int64(key)
    result = await session.execute(select(func.pg_try_advisory_xact_lock(lock_key)))
    return bool(result.scalar_one())


async def set_local_statement_timeout(session: AsyncSession, seconds: float) -> None:
    """Cancel any statement that runs longer than `seconds` until the transaction ends.

    Transaction-local, so it never leaks onto a pooled connection. A cancelled
    statement fails with SQLSTATE 57014 and aborts the transaction.

    Raises ValueError for a value that is not positive and finite or is too large,
    and RuntimeError outside a transaction.
    """
    if isinstance(seconds, bool) or not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(
            f"statement timeout must be a positive number of seconds, got {seconds!r}"
        )
    # Before `ceil`: a huge float multiplies to inf, and `ceil(inf)` raises
    # OverflowError.
    exact_milliseconds = seconds * 1000
    if exact_milliseconds > _STATEMENT_TIMEOUT_MAX_MS:
        raise ValueError(
            f"statement timeout must not exceed {_STATEMENT_TIMEOUT_MAX_MS} ms, got {seconds!r} s"
        )
    milliseconds = math.ceil(exact_milliseconds)
    if not session.in_transaction():
        raise RuntimeError("set_local_statement_timeout requires an active transaction")
    await session.execute(
        select(func.set_config("statement_timeout", str(milliseconds), True))
    )
    # The client gives up on a silent server a little after the server's own
    # limit.
    raw_connection = await (await session.connection()).get_raw_connection()
    if isinstance(raw_connection.dbapi_connection, BoundedConnection):
        raw_connection.dbapi_connection.allow_statement_timeout(milliseconds / 1000)
