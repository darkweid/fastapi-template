"""
RedisCache mechanics only.

Behaviour shared with InMemoryCache (hits, misses, invalidation, ttl validation,
the enabled switch, payloads of an older shape) is asserted for both implementations in
test_cache_contract.py.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
import redis.exceptions as redis_exc

from src.core.cache import redis_cache
from src.core.cache.interface import CacheKey
from src.core.cache.keys import tag_version_key, value_key, version_key
from src.core.cache.redis_cache import RedisCache
from src.core.cache.serializer import JsonSerializer
from src.core.database.uow.sqlalchemy import SQLAlchemyUnitOfWork
from src.core.errors.exceptions import ServiceUnavailableException
from src.core.redis.degradation import (
    DEFAULT_RECOVERY_QUIET_MS,
    RedisDegradationReporter,
)
from tests.fakes.db import FakeAsyncSession
from tests.fakes.redis import InMemoryRedis
from tests.helpers.logs import capture_logger

KEY = CacheKey(namespace="user:1", suffix="summary")
TAGGED_KEY = CacheKey(namespace="user:1", suffix="summary", tags=("users", "roles"))


@pytest.fixture
def fake_redis() -> InMemoryRedis:
    return InMemoryRedis()


@pytest.fixture
def cache(fake_redis: InMemoryRedis) -> RedisCache:
    return RedisCache(
        redis_client=fake_redis,
        serializer=JsonSerializer(),
        prefix="cache",
        default_ttl=60,
        # The quiet window would mask a recovery reported by the wrong operation.
        reporter=RedisDegradationReporter("Cache", recovery_quiet_ms=0),
    )


@pytest.fixture
def sentry_capture(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    capture = MagicMock()
    monkeypatch.setattr(
        "src.core.redis.degradation.sentry_sdk.capture_message", capture
    )
    return capture


async def _value_key(fake_redis: InMemoryRedis, key: CacheKey) -> str:
    counters = [version_key("cache", key.namespace)]
    counters.extend(tag_version_key("cache", tag) for tag in key.tags)
    versions = [await fake_redis.get(counter) or "" for counter in counters]
    return value_key("cache", key.namespace, ".".join(versions), key.suffix)


async def test_get_uses_single_redis_round_trip(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    await cache.set(KEY, {"name": "ada"}, ttl=60)
    fake_redis.cache_eval_calls = 0

    await cache.get(KEY)

    assert fake_redis.cache_eval_calls == 1


async def test_invalidate_deletes_the_namespace_counter(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    await cache.set(KEY, {"name": "ada"}, ttl=60)

    await cache.invalidate(KEY.namespace)

    assert await fake_redis.get("cache-ver:user:1") is None


async def test_tagged_get_still_uses_a_single_round_trip(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    # Every tag adds a counter to resolve, but all of them are read inside the one
    # script call - a tag must not cost a round trip.
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=60)
    fake_redis.cache_eval_calls = 0

    await cache.get(TAGGED_KEY)

    assert fake_redis.cache_eval_calls == 1


async def test_tagged_value_key_composes_every_version(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    # Counters appear in the key's own sorted tag order, after the namespace one.
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=30)

    assert await fake_redis.ttl(await _value_key(fake_redis, TAGGED_KEY)) == 30


async def test_writes_on_a_pinned_clock_still_start_distinct_generations(
    fake_redis: InMemoryRedis, cache: RedisCache
) -> None:
    # Real Redis's clock moves between scripts; a fake whose pinned clock handed
    # out one generation twice would let a retired value come back in tests only.
    fake_redis.wall_clock = lambda: 1_700_000_000.0
    await cache.set(KEY, {"name": "ada"}, ttl=60)
    first = await fake_redis.get("cache-ver:user:1")
    await cache.invalidate(KEY.namespace)

    await cache.set(KEY, {"name": "grace"}, ttl=60)

    assert await fake_redis.get("cache-ver:user:1") != first


async def test_invalidate_tags_deletes_every_tag_counter(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    await cache.set(TAGGED_KEY, {"name": "ada"}, ttl=60)

    await cache.invalidate_tags("users", "roles")

    assert await fake_redis.get("cache-tag:users") is None
    assert await fake_redis.get("cache-tag:roles") is None


async def test_invalidate_tags_swallows_connection_failure(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    fake_redis.fail_next_commands(1)

    await cache.invalidate_tags("users")


async def test_stored_value_carries_requested_ttl(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    await cache.set(KEY, {"name": "ada"}, ttl=30)

    assert await fake_redis.ttl(await _value_key(fake_redis, KEY)) == 30


async def test_get_returns_none_when_redis_is_unreachable(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    fake_redis.fail_next_commands(1)

    assert await cache.get(KEY) is None


async def test_set_swallows_connection_failure(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    fake_redis.fail_next_commands(1)

    await cache.set(KEY, {"name": "ada"}, ttl=60)


async def test_invalidate_swallows_connection_failure(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    fake_redis.fail_next_commands(1)

    await cache.invalidate(KEY.namespace)


async def test_timeout_is_treated_as_a_cache_outage(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    fake_redis.fail_next_commands(1, error=redis_exc.TimeoutError("slow"))

    assert await cache.get(KEY) is None


async def test_redis_failure_is_reported_once(
    cache: RedisCache, fake_redis: InMemoryRedis, sentry_capture: MagicMock
) -> None:
    fake_redis.fail_next_commands(2)

    await cache.get(KEY)
    await cache.get(KEY)

    assert sentry_capture.call_count == 1


async def test_command_error_propagates_instead_of_faking_an_outage(
    cache: RedisCache, fake_redis: InMemoryRedis, sentry_capture: MagicMock
) -> None:
    # A ResponseError is a bug in the command or the script, not a cache outage:
    # swallowing it would drop the write silently and burn the degradation
    # reporter's cooldown, muting the report of a genuine Redis failure.
    fake_redis.fail_next_commands(1, error=redis_exc.ResponseError("invalid expire"))

    with pytest.raises(redis_exc.ResponseError):
        await cache.set(KEY, {"name": "ada"}, ttl=60)

    sentry_capture.assert_not_called()


async def test_disabled_cache_never_touches_redis(fake_redis: InMemoryRedis) -> None:
    cache = RedisCache(
        redis_client=fake_redis,
        serializer=JsonSerializer(),
        prefix="cache",
        default_ttl=60,
        enabled=False,
    )

    await cache.set(KEY, {"name": "ada"}, ttl=60)

    assert await cache.get(KEY) is None
    assert fake_redis.cache_eval_calls == 0


REFUSALS = [
    redis_exc.OutOfMemoryError("command not allowed when used memory > 'maxmemory'."),
    redis_exc.ReadOnlyError("You can't write against a read only replica."),
    # The texts a real Redis answers; redis-py has no class for them.
    redis_exc.ResponseError("MISCONF Redis is configured to save RDB snapshots, but"),
    redis_exc.ResponseError("NOREPLICAS Not enough good replicas to write."),
    redis_exc.MaxConnectionsError("No free connection in the Redis pool"),
]
each_refusal = pytest.mark.parametrize(
    "refusal", REFUSALS, ids=["OOM", "READONLY", "MISCONF", "NOREPLICAS", "full-pool"]
)


@each_refusal
async def test_requests_survive_a_redis_that_refuses_work(
    cache: RedisCache,
    fake_redis: InMemoryRedis,
    sentry_capture: MagicMock,
    refusal: redis_exc.RedisError,
) -> None:
    """Raised, each would turn every request of a cached route into a 500."""
    reservation = await cache.reserve(KEY)
    fake_redis.fail_next_commands(3, error=refusal)

    assert await cache.get(KEY) is None
    assert await cache.reserve(KEY) is None
    await cache.set_reserved(KEY, "{}", reservation, ttl=60)

    assert fake_redis._failures == 0  # noqa: SLF001
    assert sentry_capture.call_count == 1


@each_refusal
@pytest.mark.parametrize("operation", ["delete", "invalidate", "invalidate_tags"])
async def test_a_deletion_a_live_redis_refused_is_raised(
    cache: RedisCache,
    fake_redis: InMemoryRedis,
    sentry_capture: MagicMock,
    refusal: redis_exc.RedisError,
    operation: str,
) -> None:
    """Redis still serves reads, so the value the caller meant to retire - a
    revoked right among them - would be served with nobody told. A 503 is not
    captured by itself, so the failure files one event, not two."""
    calls = {
        "delete": lambda: cache.delete(KEY),
        "invalidate": lambda: cache.invalidate(KEY.namespace),
        "invalidate_tags": lambda: cache.invalidate_tags("users"),
    }
    fake_redis.fail_next_commands(1, error=refusal)

    with pytest.raises(ServiceUnavailableException) as raised:
        await calls[operation]()

    assert not raised.value.capture_to_sentry
    sentry_capture.assert_called_once()


async def test_a_deletion_refused_after_the_commit_reaches_sentry(
    cache: RedisCache, fake_redis: InMemoryRedis, sentry_capture: MagicMock
) -> None:
    """The hook runner swallows what a hook raises, so a log line was all that told
    of a stale value left serving."""
    uow = SQLAlchemyUnitOfWork(FakeAsyncSession())  # type: ignore[arg-type]
    async with uow:
        uow.add_after_commit_hook(lambda: cache.invalidate(KEY.namespace))
        fake_redis.fail_next_commands(1, error=redis_exc.ReadOnlyError("read only"))
        await uow.commit()

    sentry_capture.assert_called_once()
    assert sentry_capture.call_args.kwargs["tags"]["redis.error"] == "ReadOnlyError"


async def test_a_deletion_with_a_broken_script_is_no_outage(
    cache: RedisCache, fake_redis: InMemoryRedis, sentry_capture: MagicMock
) -> None:
    fake_redis.fail_next_commands(1, error=redis_exc.ResponseError("ERR script"))

    with pytest.raises(redis_exc.ResponseError):
        await cache.invalidate(KEY.namespace)

    sentry_capture.assert_not_called()


class HungRedis:
    """Accepts a command and never answers."""

    def __init__(self) -> None:
        self.calls = 0

    async def eval(self, *_: object) -> None:
        self.calls += 1
        await asyncio.Event().wait()


@pytest.fixture
def hung_redis(monkeypatch: pytest.MonkeyPatch) -> HungRedis:
    monkeypatch.setattr(redis_cache, "CALL_DEADLINE_SECONDS", 0.01)
    return HungRedis()


async def test_a_hung_redis_costs_a_miss_one_deadline(
    hung_redis: HungRedis, sentry_capture: MagicMock
) -> None:
    """A read, a reservation and a write each waiting out the client's timeouts
    held a request for 10 to 20 seconds."""
    cache = RedisCache(hung_redis, JsonSerializer(), prefix="cache", default_ttl=60)  # type: ignore[arg-type]

    async with asyncio.timeout(5):
        value = await cache.get_or_set(KEY, AsyncMock(return_value={"name": "ada"}))

    assert value == {"name": "ada"}
    assert hung_redis.calls == 1
    assert sentry_capture.call_args.kwargs["tags"]["redis.error"] == "TimeoutError"


async def test_a_reservation_and_a_write_have_the_deadline_too(
    hung_redis: HungRedis,
) -> None:
    cache = RedisCache(hung_redis, JsonSerializer(), prefix="cache", default_ttl=60)  # type: ignore[arg-type]

    async with asyncio.timeout(5):
        assert await cache.reserve(KEY) is None
        await cache.set_reserved(KEY, "{}", ("1",))

    assert hung_redis.calls == 2


async def test_an_invalidation_outlasts_the_deadline(hung_redis: HungRedis) -> None:
    """Given up early, it would leave the stale value served by a slow Redis."""
    cache = RedisCache(hung_redis, JsonSerializer(), prefix="cache", default_ttl=60)  # type: ignore[arg-type]

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0.1):
            await cache.invalidate(KEY.namespace)


async def test_a_read_delete_or_invalidation_does_not_report_recovery(
    cache: RedisCache, fake_redis: InMemoryRedis, sentry_capture: MagicMock
) -> None:
    # Under OOM these still succeed; recovering on one would close the incident
    # and reopen it on the next refused write, once per miss.
    fake_redis.fail_next_commands(1)
    await cache.get(KEY)

    await cache.get(KEY)
    await cache.delete(KEY)
    await cache.invalidate(KEY.namespace)

    assert sentry_capture.call_count == 1


async def test_a_failed_reservation_runs_the_factory_and_stores_nothing(
    cache: RedisCache, fake_redis: InMemoryRedis, sentry_capture: MagicMock
) -> None:
    """With no generation to compare against, a store could bring back a value an
    invalidation retired."""
    reserve = cache._reserve_counters  # noqa: SLF001

    async def fail_then_reserve(counters: list[str]) -> tuple[str, ...] | None:
        fake_redis.fail_next_commands(1)
        return await reserve(counters)

    cache._reserve_counters = fail_then_reserve  # type: ignore[method-assign]
    factory = AsyncMock(return_value={"name": "ada"})

    assert await cache.get_or_set(KEY, factory, ttl=60) == {"name": "ada"}

    factory.assert_awaited_once()
    assert await cache.get(KEY) is None
    assert sentry_capture.call_count == 1


async def test_a_reservation_or_a_refused_store_does_not_report_recovery(
    cache: RedisCache, fake_redis: InMemoryRedis, sentry_capture: MagicMock
) -> None:
    """Both only read when the counters exist, and a full Redis answers reads."""
    reservation = await cache.reserve(KEY)
    await cache.invalidate(KEY.namespace)
    await cache.reserve(KEY)
    fake_redis.fail_next_commands(1)
    await cache.get(KEY)

    await cache.reserve(KEY)
    await cache.set_reserved(KEY, "{}", reservation, ttl=60)

    assert sentry_capture.call_count == 1


async def test_a_bad_ttl_creates_no_counter(
    cache: RedisCache, fake_redis: InMemoryRedis
) -> None:
    with pytest.raises(ValueError):
        await cache.set(KEY, {"name": "ada"}, ttl=0)

    assert fake_redis.keys_snapshot() == []


async def test_a_successful_write_reports_recovery_after_the_quiet_window(
    fake_redis: InMemoryRedis, sentry_capture: MagicMock
) -> None:
    now_ms = [0]
    cache = RedisCache(
        redis_client=fake_redis,
        serializer=JsonSerializer(),
        prefix="cache",
        default_ttl=60,
        reporter=RedisDegradationReporter("Cache", clock=lambda: now_ms[0]),
    )
    fake_redis.fail_next_commands(1)
    await cache.get(KEY)

    now_ms[0] = DEFAULT_RECOVERY_QUIET_MS - 1
    await cache.set(KEY, {"name": "ada"}, ttl=60)
    assert sentry_capture.call_count == 1

    now_ms[0] = DEFAULT_RECOVERY_QUIET_MS
    await cache.set(KEY, {"name": "ada"}, ttl=60)
    assert sentry_capture.call_count == 2
    assert "recovered" in sentry_capture.call_args_list[1].args[0]


async def test_fake_out_of_memory_refuses_only_the_write(
    cache: RedisCache, fake_redis: InMemoryRedis, sentry_capture: MagicMock
) -> None:
    """The fake refuses what real Redis refuses under OOM and nothing else: one
    that also refused reads would hide a recovery reported on a read."""
    await cache.set(KEY, {"name": "ada"}, ttl=60)
    fake_redis.out_of_memory = True

    assert await cache.get(KEY) == {"name": "ada"}
    await cache.set(KEY, {"name": "grace"}, ttl=60)
    await cache.invalidate(KEY.namespace)

    assert sentry_capture.call_count == 1
    assert sentry_capture.call_args.kwargs["tags"]["redis.error"] == "OutOfMemoryError"
    assert await cache.get(KEY) is None


async def test_a_failed_operation_logs_no_command(
    cache: RedisCache,
    fake_redis: InMemoryRedis,
    sentry_capture: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    refused = redis_exc.ConnectionError("redis://:hunter2@cache:6379")
    for command in ("get", "mget", "set", "delete", "evalsha", "eval"):
        monkeypatch.setattr(
            fake_redis, command, AsyncMock(side_effect=refused), raising=False
        )

    with capture_logger(caplog, redis_cache.logger):
        await cache.get(KEY)
        await cache.invalidate(KEY.namespace)

    assert caplog.text.count("ConnectionError") == 2
    assert "hunter2" not in caplog.text
