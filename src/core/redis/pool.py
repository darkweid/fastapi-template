import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

from redis.asyncio import BlockingConnectionPool
import redis.exceptions as redis_exc

# True while the current task waits for a pooled connection. A timeout alone cannot
# tell a pool with no free connection from a Redis that does not answer.
_waiting_for_connection: ContextVar[bool] = ContextVar(
    "waiting_for_connection", default=False
)
_POOL_IS_FULL = "No free connection in the Redis pool"


class WaitingConnectionPool(BlockingConnectionPool):
    """
    Queues callers above `max_connections` for up to `timeout` seconds.

    Raises `MaxConnectionsError` when the wait runs out, where redis-py raises the
    same bare `ConnectionError` as for an unreachable Redis. `aclose` fails the
    callers still in the queue, which would open a released connection again.
    """

    _is_closed = False

    async def aclose(self) -> None:
        self._is_closed = True
        async with self._condition:
            self._condition.notify_all()
        await super().aclose()

    def can_get_connection(self) -> bool:
        # The wait loop evaluates this in the waiting task itself.
        is_free = bool(super().can_get_connection())
        if self._is_closed and (_waiting_for_connection.get() or not is_free):
            _waiting_for_connection.set(False)
            raise redis_exc.ConnectionError("The Redis client is closed")
        _waiting_for_connection.set(not is_free)
        return is_free

    async def get_connection(
        self, command_name: Any = None, *keys: Any, **options: Any
    ) -> Any:
        _waiting_for_connection.set(False)
        try:
            return await super().get_connection()  # type: ignore[no-untyped-call]
        except redis_exc.ConnectionError:
            if _waiting_for_connection.get():
                raise redis_exc.MaxConnectionsError(_POOL_IS_FULL) from None
            raise


@asynccontextmanager
async def redis_deadline(seconds: float) -> AsyncIterator[None]:
    """
    Bound the Redis calls inside, the wait for a connection included.

    Raises `MaxConnectionsError` when the time went on waiting for a connection and
    redis-py's `TimeoutError` otherwise. A command cut short closes its connection,
    so its late reply never reaches another caller.
    """
    _waiting_for_connection.set(False)
    try:
        async with asyncio.timeout(seconds):
            yield
    except TimeoutError:
        if _waiting_for_connection.get():
            raise redis_exc.MaxConnectionsError(_POOL_IS_FULL) from None
        raise redis_exc.TimeoutError(f"No answer from Redis in {seconds}s") from None
