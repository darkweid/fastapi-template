"""
One suite, both Cache implementations.

Everything a caller may rely on regardless of which implementation is bound runs
here against RedisCache (on the fake Redis) and InMemoryCache alike, so a
semantic divergence between the two - the in-memory one is what every other test
in this repository actually exercises - fails immediately instead of surfacing in
production. Storage mechanics that only one of them has (Redis round-trip
counting, Sentry degradation reporting, clock-driven expiry) stay in the
per-implementation modules.
"""

from collections.abc import Callable
from functools import partial

import pytest

from src.core.cache.interface import Cache, CacheKey
from src.core.cache.memory_cache import InMemoryCache
from src.core.cache.redis_cache import RedisCache
from src.core.cache.serializer import JsonSerializer
from src.core.schemas import Base
from tests.fakes.redis import InMemoryRedis

KEY = CacheKey(namespace="user:1", suffix="summary")
OTHER_KEY = CacheKey(namespace="user:1", suffix="contacts")
TAGGED_KEY = CacheKey(namespace="user:1", suffix="summary", tags=("users",))
OTHER_TAGGED_KEY = CacheKey(namespace="user:2", suffix="summary", tags=("users",))


class Sample(Base):
    name: str


@pytest.fixture
def fake_redis() -> InMemoryRedis:
    return InMemoryRedis()


@pytest.fixture(params=["redis", "memory"])
def make_cache(
    request: pytest.FixtureRequest, fake_redis: InMemoryRedis
) -> Callable[..., Cache]:
    if request.param == "redis":
        return partial(
            RedisCache,
            redis_client=fake_redis,
            serializer=JsonSerializer(),
            prefix="cache",
            default_ttl=60,
        )
    return partial(
        InMemoryCache,
        serializer=JsonSerializer(),
        default_ttl=60,
    )


@pytest.fixture
def cache(make_cache: Callable[..., Cache]) -> Cache:
    return make_cache()


async def test_get_returns_none_on_miss(cache: Cache) -> None:
    assert await cache.get(KEY) is None
    assert await cache.get_raw(KEY) is None


async def test_set_then_get_returns_value(cache: Cache) -> None:
    await cache.set(KEY, {"name": "ada"}, ttl=60)

    assert await cache.get(KEY) == {"name": "ada"}


async def test_typed_get_decodes_into_the_requested_model(cache: Cache) -> None:
    await cache.set(KEY, Sample(name="ada"), ttl=60)

    assert await cache.get(KEY, model=Sample) == Sample(name="ada")


async def test_invalidate_makes_value_unreachable(cache: Cache) -> None:
    await cache.set(KEY, {"name": "ada"}, ttl=60)

    await cache.invalidate(KEY.namespace)

    assert await cache.get(KEY) is None


async def test_value_written_after_invalidate_is_readable(cache: Cache) -> None:
    await cache.set(KEY, {"name": "ada"}, ttl=60)
    await cache.invalidate(KEY.namespace)

    await cache.set(KEY, {"name": "grace"}, ttl=60)

    assert await cache.get(KEY) == {"name": "grace"}


async def test_invalidated_value_stays_unreachable_after_a_sibling_write(
    cache: Cache,
) -> None:
    # The sibling write recreates the namespace counter; a generation that
    # restarted where it once was would address the retired entry again.
    await cache.set(KEY, {"name": "ada"}, ttl=60)
    await cache.invalidate(KEY.namespace)

    await cache.set(OTHER_KEY, {"name": "grace"}, ttl=60)

    assert await cache.get(KEY) is None


async def test_tag_invalidation_crosses_namespaces(cache: Cache) -> None:
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=60)
    await cache.set(OTHER_TAGGED_KEY, {"name": "grace"}, ttl=60)

    await cache.invalidate_tags("users")

    assert await cache.get(TAGGED_KEY) is None
    assert await cache.get(OTHER_TAGGED_KEY) is None


async def test_tag_invalidation_spares_untagged_entries(cache: Cache) -> None:
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=60)
    await cache.set(OTHER_KEY, {"phone": "1"}, ttl=60)

    await cache.invalidate_tags("users")

    assert await cache.get(OTHER_KEY) == {"phone": "1"}


async def test_tag_invalidation_spares_entries_carrying_another_tag(
    cache: Cache,
) -> None:
    other_tag_key = CacheKey(namespace="user:1", suffix="roles", tags=("roles",))
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=60)
    await cache.set(other_tag_key, {"role": "admin"}, ttl=60)

    await cache.invalidate_tags("users")

    assert await cache.get(TAGGED_KEY) is None
    assert await cache.get(other_tag_key) == {"role": "admin"}


async def test_namespace_invalidation_still_drops_a_tagged_entry(cache: Cache) -> None:
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=60)
    await cache.set(OTHER_TAGGED_KEY, {"name": "grace"}, ttl=60)

    await cache.invalidate(TAGGED_KEY.namespace)

    assert await cache.get(TAGGED_KEY) is None
    assert await cache.get(OTHER_TAGGED_KEY) == {"name": "grace"}


async def test_value_written_after_tag_invalidation_is_readable(cache: Cache) -> None:
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=60)
    await cache.invalidate_tags("users")

    await cache.set(TAGGED_KEY, {"name": "grace"}, ttl=60)

    assert await cache.get(TAGGED_KEY) == {"name": "grace"}


async def test_multiple_tags_are_invalidated_in_one_call(cache: Cache) -> None:
    roles_key = CacheKey(namespace="user:1", suffix="roles", tags=("roles",))
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=60)
    await cache.set(roles_key, {"role": "admin"}, ttl=60)

    await cache.invalidate_tags("users", "roles")

    assert await cache.get(TAGGED_KEY) is None
    assert await cache.get(roles_key) is None


async def test_an_entry_dies_when_any_of_its_tags_is_invalidated(cache: Cache) -> None:
    key = CacheKey(namespace="user:1", suffix="summary", tags=("users", "roles"))
    await cache.set(key, {"name": "ada"}, ttl=60)

    await cache.invalidate_tags("roles")

    assert await cache.get(key) is None


async def test_tag_order_does_not_change_the_address(cache: Cache) -> None:
    written = CacheKey(namespace="user:1", suffix="summary", tags=("users", "roles"))
    read = CacheKey(namespace="user:1", suffix="summary", tags=("roles", "users"))
    await cache.set(written, {"name": "ada"}, ttl=60)

    assert await cache.get(read) == {"name": "ada"}


async def test_invalidate_tags_without_tags_changes_nothing(cache: Cache) -> None:
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=60)

    await cache.invalidate_tags()

    assert await cache.get(TAGGED_KEY) == {"name": "ada"}


async def test_delete_removes_only_the_addressed_key(cache: Cache) -> None:
    await cache.set(KEY, {"name": "ada"}, ttl=60)
    await cache.set(OTHER_KEY, {"phone": "1"}, ttl=60)

    await cache.delete(KEY)

    assert await cache.get(KEY) is None
    assert await cache.get(OTHER_KEY) == {"phone": "1"}


@pytest.mark.parametrize("payload", ['{"unexpected": 1}', "not json"])
async def test_a_payload_of_an_older_shape_is_a_miss_the_next_value_replaces(
    cache: Cache, payload: str
) -> None:
    calls: list[int] = []

    async def factory() -> Sample:
        calls.append(1)
        return Sample(name="ada")

    await cache.set_raw(KEY, payload, ttl=60)

    assert await cache.get(KEY, model=Sample) is None
    for _ in range(2):
        value = await cache.get_or_set(KEY, factory, ttl=60, model=Sample)
        assert value == Sample(name="ada")
    assert len(calls) == 1


async def test_a_stored_none_is_computed_again(cache: Cache) -> None:
    calls: list[int] = []

    async def factory() -> Sample | None:
        calls.append(1)
        return Sample(name="ada") if len(calls) > 1 else None

    assert await cache.get_or_set(KEY, factory, ttl=60, model=Sample | None) is None
    for _ in range(2):
        value = await cache.get_or_set(KEY, factory, ttl=60, model=Sample | None)
        assert value == Sample(name="ada")
    assert len(calls) == 2


@pytest.mark.parametrize("ttl", [0, -1])
async def test_non_positive_ttl_is_rejected(cache: Cache, ttl: int) -> None:
    with pytest.raises(ValueError, match="positive"):
        await cache.set(KEY, {"name": "ada"}, ttl=ttl)

    with pytest.raises(ValueError, match="positive"):
        await cache.set_raw(KEY, '{"name": "ada"}', ttl=ttl)


async def test_get_or_set_runs_the_factory_once(cache: Cache) -> None:
    calls: list[int] = []

    async def factory() -> Sample:
        calls.append(1)
        return Sample(name="ada")

    first = await cache.get_or_set(KEY, factory, ttl=60, model=Sample)
    second = await cache.get_or_set(KEY, factory, ttl=60, model=Sample)

    assert first == second == Sample(name="ada")
    assert len(calls) == 1


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "warm"])
@pytest.mark.parametrize("by_tag", [False, True], ids=["namespace", "tag"])
async def test_a_value_computed_across_an_invalidation_is_not_stored(
    cache: Cache, by_tag: bool, warm: bool
) -> None:
    """The factory read the row before the invalidation, so storing what it built
    would serve the old row until its ttl. Cold is the read right after another
    invalidation: no counter exists for the miss to remember."""
    if warm:
        await cache.set(OTHER_TAGGED_KEY, {"name": "grace"}, ttl=60)
        await cache.set(OTHER_KEY, {"phone": "1"}, ttl=60)

    async def factory() -> Sample:
        if by_tag:
            await cache.invalidate_tags("users")
        else:
            await cache.invalidate(TAGGED_KEY.namespace)
        return Sample(name="stale")

    returned = await cache.get_or_set(TAGGED_KEY, factory, ttl=60, model=Sample)

    assert returned == Sample(name="stale")
    assert await cache.get(TAGGED_KEY) is None


@pytest.mark.parametrize("by_tag", [False, True], ids=["namespace", "tag"])
async def test_a_stale_value_does_not_replace_one_stored_after_the_invalidation(
    cache: Cache, by_tag: bool
) -> None:
    """The second reader starts the counters again: present is not enough, they
    must be the generations the first reader reserved."""

    async def fresh_factory() -> Sample:
        return Sample(name="fresh")

    async def stale_factory() -> Sample:
        if by_tag:
            await cache.invalidate_tags("users")
        else:
            await cache.invalidate(TAGGED_KEY.namespace)
        await cache.get_or_set(TAGGED_KEY, fresh_factory, ttl=60, model=Sample)
        return Sample(name="stale")

    await cache.get_or_set(TAGGED_KEY, stale_factory, ttl=60, model=Sample)

    assert await cache.get(TAGGED_KEY, model=Sample) == Sample(name="fresh")


async def test_an_unrelated_invalidation_does_not_discard_the_value(
    cache: Cache,
) -> None:
    async def factory() -> Sample:
        await cache.invalidate("user:2")
        await cache.invalidate_tags("roles")
        return Sample(name="ada")

    await cache.get_or_set(TAGGED_KEY, factory, ttl=60, model=Sample)

    assert await cache.get(TAGGED_KEY, model=Sample) == Sample(name="ada")


async def test_concurrent_misses_share_a_reservation(cache: Cache) -> None:
    """A second miss must not restart the counters under the first."""
    first = await cache.reserve(TAGGED_KEY)
    second = await cache.reserve(TAGGED_KEY)

    assert first == second
    await cache.set_reserved(TAGGED_KEY, '{"name": "ada"}', first, ttl=60)
    assert await cache.get(TAGGED_KEY) == {"name": "ada"}


async def test_a_reservation_serves_nothing_by_itself(cache: Cache) -> None:
    await cache.reserve(KEY)

    assert await cache.get(KEY) is None


async def test_no_reservation_stores_nothing(cache: Cache) -> None:
    await cache.set_reserved(KEY, '{"name": "ada"}', None, ttl=60)

    assert await cache.get(KEY) is None


async def test_a_bad_ttl_raises_without_a_reservation(cache: Cache) -> None:
    """The reservation is None whenever the cache is off, which must not hide a
    ttl that fails the day it is turned on."""
    with pytest.raises(ValueError):
        await cache.set_reserved(KEY, "1", None, ttl=0)


async def test_a_disabled_cache_reserves_nothing(
    make_cache: Callable[..., Cache],
) -> None:
    assert await make_cache(enabled=False).reserve(KEY) is None


async def test_disabled_cache_neither_stores_nor_reads(
    make_cache: Callable[..., Cache],
) -> None:
    disabled = make_cache(enabled=False)

    await disabled.set(KEY, {"name": "ada"}, ttl=60)

    assert await disabled.get(KEY) is None
    assert await disabled.get_raw(KEY) is None


async def test_disabled_cache_neither_deletes_nor_invalidates(
    cache: Cache, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The switch is flipped on a live instance because that is the only way to
    # observe what a disabled delete/invalidate did: a separately constructed
    # disabled cache has nothing stored to leave alone in the first place.
    await cache.set(KEY, {"name": "ada"}, ttl=60)
    await cache.set(TAGGED_KEY, {"name": "grace"}, ttl=60)
    monkeypatch.setattr(cache, "_enabled", False)

    await cache.delete(KEY)
    await cache.invalidate(KEY.namespace)
    await cache.invalidate_tags("users")

    monkeypatch.setattr(cache, "_enabled", True)
    assert await cache.get(KEY) == {"name": "ada"}
    assert await cache.get(TAGGED_KEY) == {"name": "grace"}
