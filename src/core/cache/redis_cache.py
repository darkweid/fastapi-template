from collections.abc import Sequence
from typing import Any, cast

from redis.asyncio import Redis
import redis.exceptions as redis_exc

from loggers import get_logger
from src.core.cache.base import BaseCache, CacheUnavailableError
from src.core.cache.interface import CacheKey, CacheReservation, Serializer
from src.core.cache.redis_scripts import (
    CACHE_DELETE_SCRIPT,
    CACHE_GET_SCRIPT,
    CACHE_INVALIDATE_SCRIPT,
    CACHE_RESERVE_SCRIPT,
    CACHE_SET_SCRIPT,
)
from src.core.errors.describe import describe_error
from src.core.errors.exceptions import ServiceUnavailableException
from src.core.redis.degradation import RedisDegradationReporter
from src.core.redis.pool import redis_deadline

logger = get_logger(__name__)

# How long a miss may take between its reservation and its write; a value computed
# for longer is not stored. A miss that stores nothing leaves its counters for as
# long, and a path-derived namespace makes one per guessed id.
RESERVATION_TTL_SECONDS = 300

# How long a request waits for the cache: a read, a reservation or a write that takes
# longer costs more than computing the value.
CALL_DEADLINE_SECONDS = 0.5


UNREACHABLE_ERRORS = (redis_exc.ConnectionError, redis_exc.TimeoutError)
OUTAGE_ERRORS = (
    *UNREACHABLE_ERRORS,
    redis_exc.OutOfMemoryError,
    redis_exc.ReadOnlyError,
)
# redis-py has no class for these answers.
OUTAGE_PREFIXES = ("MISCONF ", "NOREPLICAS ")


def _is_outage(error: redis_exc.RedisError) -> bool:
    """
    True for a Redis that is unreachable, busy or refusing writes: out of memory
    (`OOM`), unable to persist (`MISCONF`), demoted to a replica (`READONLY`) or
    short of replicas (`NOREPLICAS`).

    Any other error, a broken script above all, is a bug: swallowed, it would stay
    hidden and burn the degradation reporter's cooldown on a fake outage.
    """
    return isinstance(error, OUTAGE_ERRORS) or str(error).startswith(OUTAGE_PREFIXES)


def _is_unreachable(error: redis_exc.RedisError) -> bool:
    # MaxConnectionsError is a ConnectionError, but the Redis behind it is healthy.
    return isinstance(error, UNREACHABLE_ERRORS) and not isinstance(
        error, redis_exc.MaxConnectionsError
    )


class RedisCache(BaseCache):
    """
    Redis-backed cache with namespace versioning.

    Reads and writes go through Lua so that resolving every version counter the
    key composes from - the namespace and each of its tags - and touching the
    value happen in a single round trip. A read, a reservation or a write has
    `CALL_DEADLINE_SECONDS` and swallows an outage (it must not fail a request);
    programmer errors - unserializable values, a ttl that is not positive, a
    rejected command - are raised. Only a stored value reports recovery.

    A deletion swallows only an unreachable Redis. While Redis answers, the value
    it failed to delete is still being served, so the caller has to know: any other
    outage is reported and raised as `ServiceUnavailableException`. For the same
    reason it takes the client's own timeouts, not the deadline.
    """

    def __init__(
        self,
        redis_client: Redis,
        serializer: Serializer,
        *,
        prefix: str,
        default_ttl: int,
        enabled: bool = True,
        reporter: RedisDegradationReporter | None = None,
    ) -> None:
        super().__init__(
            serializer,
            prefix=prefix,
            default_ttl=default_ttl,
            enabled=enabled,
        )
        self._redis = redis_client
        self._reporter = reporter or RedisDegradationReporter("Cache")

    def _namespace_prefix(self, namespace: str) -> str:
        return f"{self._prefix}:{namespace}"

    async def _eval(self, script: str, counters: Sequence[str], *args: Any) -> Any:
        return await self._redis.eval(script, len(counters), *counters, *args)

    async def _eval_or_unavailable(
        self, operation: str, script: str, counters: Sequence[str], *args: Any
    ) -> Any:
        try:
            async with redis_deadline(CALL_DEADLINE_SECONDS):
                return await self._eval(script, counters, *args)
        except redis_exc.RedisError as error:
            if not _is_outage(error):
                raise
            self._on_outage(operation, counters, error)
            raise CacheUnavailableError from None

    async def _eval_deletion(
        self, operation: str, script: str, counters: Sequence[str], *args: Any
    ) -> None:
        try:
            await self._eval(script, counters, *args)
        except redis_exc.RedisError as error:
            if not _is_outage(error):
                raise
            self._on_outage(operation, counters, error)
            if not _is_unreachable(error):
                # Reported above, for a caller that swallows it: an after-commit
                # hook. This class is not captured again on its way to a 503.
                raise ServiceUnavailableException(
                    "Service is temporarily unavailable. Please try again later."
                ) from None

    async def _read_raw(self, key: CacheKey) -> str | None:
        raw = await self._eval_or_unavailable(
            "read",
            CACHE_GET_SCRIPT,
            self._counter_keys(key),
            self._namespace_prefix(key.namespace),
            key.suffix,
        )
        logger.debug("[Cache] %s %s", "miss" if raw is None else "hit", key)
        return cast(str | None, raw)

    async def _reserve_counters(self, counters: Sequence[str]) -> CacheReservation:
        # Not a recovery: with every counter present this read and extended them at
        # most, which a full Redis still does.
        return tuple(
            await self._eval_or_unavailable(
                "reserve",
                CACHE_RESERVE_SCRIPT,
                counters,
                str(RESERVATION_TTL_SECONDS),
            )
        )

    async def _write_raw(
        self, key: CacheKey, raw: str, ttl: int, reservation: CacheReservation
    ) -> None:
        stored = await self._eval_or_unavailable(
            "write",
            CACHE_SET_SCRIPT,
            self._counter_keys(key),
            self._namespace_prefix(key.namespace),
            key.suffix,
            raw,
            str(ttl),
            *reservation,
        )
        if not stored:
            logger.debug("[Cache] %s invalidated while computed, not stored", key)
            return
        # Only a write proves recovery: under OOM a read or a DEL still succeeds,
        # so recovering on one would restart the cooldown on every miss.
        self._reporter.report_recovered()

    async def _drop(self, key: CacheKey) -> None:
        await self._eval_deletion(
            "delete",
            CACHE_DELETE_SCRIPT,
            self._counter_keys(key),
            self._namespace_prefix(key.namespace),
            key.suffix,
        )

    async def _retire_counters(self, counters: Sequence[str]) -> None:
        await self._eval_deletion("invalidate", CACHE_INVALIDATE_SCRIPT, counters)

    def _on_outage(
        self, operation: str, counters: Sequence[str], error: redis_exc.RedisError
    ) -> None:
        logger.warning(
            "[Cache] %s failed for %s: %s",
            operation,
            list(counters),
            describe_error(error),
        )
        self._reporter.report_degraded(error)
