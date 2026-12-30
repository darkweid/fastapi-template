from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, NamedTuple, Protocol, TypeVar

T = TypeVar("T")

# The generation of every counter of a key, in the key's own counter order.
CacheReservation = tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CacheKey:
    """Address of a cached value.

    The namespace is the entry's own invalidation unit; tags cut across namespaces.
    Tags are part of the key because a read resolves the same tag versions a write
    did.
    """

    namespace: str
    suffix: str
    tags: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # So that two keys naming the same tags in another order are equal.
        object.__setattr__(self, "tags", tuple(sorted(set(self.tags))))

    def __str__(self) -> str:
        tags = f"[{','.join(self.tags)}]" if self.tags else ""
        return f"{self.namespace}/{self.suffix}{tags}"


class CacheLookup(NamedTuple):
    """A decoded value, or on a miss the reservation to store the computed one under. A
    miss without a reservation must not be stored."""

    is_hit: bool
    value: Any = None
    reservation: CacheReservation | None = None


class CacheScope(StrEnum):
    PUBLIC = "public"
    PRIVATE = "private"


class Serializer(Protocol):
    def dumps(self, value: Any, model: type[T] | None = None) -> str: ...

    def loads(self, raw: str, model: type[T] | None = None) -> Any: ...


class Cache(Protocol):
    """A value computed on a miss is stored through `get_or_set`, or through
    `read_or_reserve` before the value is computed and `set_reserved` after: an
    invalidation in between then discards it. `set` and `set_raw` reserve at the
    write, so they are only for a value that cannot have gone stale before the call."""

    async def get(self, key: CacheKey, *, model: type[T] | None = None) -> Any: ...

    async def set(
        self, key: CacheKey, value: Any, *, ttl: int | None = None
    ) -> None: ...

    async def get_raw(self, key: CacheKey) -> str | None: ...

    async def set_raw(
        self, key: CacheKey, raw: str, *, ttl: int | None = None
    ) -> None: ...

    async def reserve(self, key: CacheKey) -> CacheReservation | None:
        """Take the key's current generations, starting the missing ones.

        A value that takes longer than five minutes to compute may be refused.
        `None` when the cache is disabled or out: the value must not be stored.
        """
        ...

    async def read_or_reserve(
        self, key: CacheKey, *, model: type[T] | None = None
    ) -> CacheLookup:
        """Read the value, or reserve its key on a miss. A read that failed reserves
        nothing: the caller would wait a second time."""
        ...

    async def set_reserved(
        self,
        key: CacheKey,
        raw: str,
        reservation: CacheReservation | None,
        *,
        ttl: int | None = None,
    ) -> None:
        """Store the value only if every generation still equals the reserved one. A
        `None` reservation stores nothing."""
        ...

    async def delete(self, key: CacheKey) -> None: ...

    async def invalidate(self, namespace: str) -> None:
        """Make every value of the namespace unreachable.

        Raises `ServiceUnavailableException` when the storage still serves reads but
        did not take the deletion. An unreachable storage is only reported.
        """
        ...

    async def invalidate_tags(self, *tags: str) -> None: ...

    async def get_or_set(
        self,
        key: CacheKey,
        factory: Callable[[], Awaitable[T]],
        *,
        ttl: int | None = None,
        model: type[T] | None = None,
    ) -> T:
        """Return the cached value, or run factory and store its result.

        A stored `None` reads as a miss, so a factory that returns `None` runs on
        every call.
        """
        ...
