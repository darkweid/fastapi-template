from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, TypeVar, cast

from loggers import get_logger
from src.core.cache.interface import (
    CacheKey,
    CacheLookup,
    CacheReservation,
    Serializer,
)
from src.core.cache.keys import tag_version_key, version_key

logger = get_logger(__name__)

T = TypeVar("T")

_MISS = CacheLookup(is_hit=False)


class CacheUnavailableError(Exception):
    """Raised by a storage method during an outage; never leaves the cache."""


class BaseCache(ABC):
    """Semantics shared by every Cache implementation.

    Subclasses supply storage only and raise `CacheUnavailableError` from a read, a
    reservation or a write that an outage prevented.
    """

    def __init__(
        self,
        serializer: Serializer,
        *,
        prefix: str,
        default_ttl: int,
        enabled: bool,
    ) -> None:
        self._serializer = serializer
        self._prefix = prefix
        self._default_ttl = default_ttl
        self._enabled = enabled

    def _counter_keys(self, key: CacheKey) -> list[str]:
        """The order is part of the value key: another order addresses another entry."""
        counters = [version_key(self._prefix, key.namespace)]
        counters.extend(tag_version_key(self._prefix, tag) for tag in key.tags)
        return counters

    def _resolve_ttl(self, ttl: int | None) -> int:
        # Before the `enabled` check, so a disabled cache does not hide a bad
        # ttl.
        resolved = self._default_ttl if ttl is None else ttl
        if resolved <= 0:
            raise ValueError(
                f"Cache ttl must be a positive number of seconds, got {resolved}."
            )
        return resolved

    async def _lookup(self, key: CacheKey, model: type[T] | None) -> CacheLookup:
        raw = await self._read_raw(key) if self._enabled else None
        if raw is None:
            return _MISS
        try:
            return CacheLookup(is_hit=True, value=self._serializer.loads(raw, model))
        except ValueError:
            # Written by an older shape of the model. The next write replaces
            # it.
            logger.warning("[Cache] stale payload for %s, reading it as a miss", key)
            return _MISS

    async def get(self, key: CacheKey, *, model: type[T] | None = None) -> Any:
        try:
            return (await self._lookup(key, model)).value
        except CacheUnavailableError:
            return None

    async def read_or_reserve(
        self, key: CacheKey, *, model: type[T] | None = None
    ) -> CacheLookup:
        try:
            found = await self._lookup(key, model)
        except CacheUnavailableError:
            return _MISS
        if found.is_hit:
            return found
        return CacheLookup(is_hit=False, reservation=await self.reserve(key))

    async def set(self, key: CacheKey, value: Any, *, ttl: int | None = None) -> None:
        await self.set_raw(key, self._serializer.dumps(value), ttl=ttl)

    async def get_raw(self, key: CacheKey) -> str | None:
        if not self._enabled:
            return None
        try:
            return await self._read_raw(key)
        except CacheUnavailableError:
            return None

    async def set_raw(self, key: CacheKey, raw: str, *, ttl: int | None = None) -> None:
        # A bad ttl must raise before the reservation creates counters.
        self._resolve_ttl(ttl)
        await self.set_reserved(key, raw, await self.reserve(key), ttl=ttl)

    async def reserve(self, key: CacheKey) -> CacheReservation | None:
        if not self._enabled:
            return None
        try:
            return await self._reserve_counters(self._counter_keys(key))
        except CacheUnavailableError:
            return None

    async def set_reserved(
        self,
        key: CacheKey,
        raw: str,
        reservation: CacheReservation | None,
        *,
        ttl: int | None = None,
    ) -> None:
        resolved_ttl = self._resolve_ttl(ttl)
        if reservation is None:
            return
        try:
            await self._write_raw(key, raw, resolved_ttl, reservation)
        except CacheUnavailableError:
            return

    async def delete(self, key: CacheKey) -> None:
        if not self._enabled:
            return
        await self._drop(key)

    async def invalidate(self, namespace: str) -> None:
        if not self._enabled:
            return
        await self._retire_counters([version_key(self._prefix, namespace)])

    async def invalidate_tags(self, *tags: str) -> None:
        """Drop every entry carrying any of these tags, across all namespaces, at one
        key deletion per tag."""
        if not self._enabled or not tags:
            return
        counters = [tag_version_key(self._prefix, tag) for tag in dict.fromkeys(tags)]
        await self._retire_counters(counters)

    async def get_or_set(
        self,
        key: CacheKey,
        factory: Callable[[], Awaitable[T]],
        *,
        ttl: int | None = None,
        model: type[T] | None = None,
    ) -> T:
        found = await self.read_or_reserve(key, model=model)
        if found.value is not None:
            # JsonSerializer.loads is untyped without a model.
            return cast(T, found.value)
        # A stored None counts as a miss here, and a hit carries no reservation.
        reservation = await self.reserve(key) if found.is_hit else found.reservation
        value = await factory()
        await self.set_reserved(
            key, self._serializer.dumps(value, model), reservation, ttl=ttl
        )
        return value

    @abstractmethod
    async def _read_raw(self, key: CacheKey) -> str | None: ...

    @abstractmethod
    async def _reserve_counters(self, counters: Sequence[str]) -> CacheReservation: ...

    @abstractmethod
    async def _write_raw(
        self, key: CacheKey, raw: str, ttl: int, reservation: CacheReservation
    ) -> None: ...

    @abstractmethod
    async def _drop(self, key: CacheKey) -> None: ...

    @abstractmethod
    async def _retire_counters(self, counters: Sequence[str]) -> None: ...
