import asyncio
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, MagicMock

from fastapi import Response
import pytest
from redis.asyncio import Redis
import redis.exceptions as redis_exc

from src.core.limiter import FastAPILimiter
from src.core.limiter.depends import RateLimiter
from src.core.limiter.fallback import InMemoryWindows
from src.core.redis.degradation import RedisDegradationReporter
from tests.helpers.requests import build_request

PREFIX = "contract-limiter"
WINDOW_MS = 60_000


@pytest.fixture
async def limiter_redis(real_redis: Redis) -> AsyncIterator[Redis]:
    """Initialize the class-level limiter on the real instance and put back what
    was there: `init` rewrites the class prefix for the rest of the session."""
    previous = (FastAPILimiter.redis, FastAPILimiter.lua_sha, FastAPILimiter.prefix)
    previous_state = (RateLimiter._fallback, RateLimiter._degradation_reporter)
    await FastAPILimiter.init(real_redis, prefix=PREFIX)
    # Class-level, so another test's outage would otherwise carry into this one.
    RateLimiter._fallback = InMemoryWindows()
    # The quiet window would mask a recovery reported by the wrong operation.
    RateLimiter._degradation_reporter = RedisDegradationReporter(
        "RateLimiter", recovery_quiet_ms=0
    )
    try:
        yield real_redis
    finally:
        FastAPILimiter.redis, FastAPILimiter.lua_sha, FastAPILimiter.prefix = previous
        RateLimiter._fallback, RateLimiter._degradation_reporter = previous_state


async def test_the_window_admits_the_limit_then_answers_the_wait(
    limiter_redis: Redis,
) -> None:
    """The wait becomes Retry-After. The counter is read back from Redis because the
    limiter falls back to memory on any Redis error and would pass without Redis."""
    limiter = RateLimiter(times=2, seconds=60)
    key = f"{PREFIX}:window"

    assert await limiter._check_limit(key) == 0  # noqa: SLF001
    assert await limiter._check_limit(key) == 0  # noqa: SLF001
    remaining_ms = await limiter._check_limit(key)  # noqa: SLF001

    assert 0 < remaining_ms <= WINDOW_MS
    assert await limiter_redis.get(key) == "2"


async def test_a_new_window_starts_counting_again(limiter_redis: Redis) -> None:
    """Once the window key is gone the caller has a fresh budget; asserting the
    key's lifetime stands in for waiting a minute."""
    limiter = RateLimiter(times=1, seconds=60)
    key = f"{PREFIX}:reset"
    assert await limiter._check_limit(key) == 0  # noqa: SLF001
    assert await limiter._check_limit(key) > 0  # noqa: SLF001

    await limiter_redis.delete(key)

    assert await limiter._check_limit(key) == 0  # noqa: SLF001
    assert await limiter_redis.get(key) == "1"
    assert 0 < await limiter_redis.pttl(key) <= WINDOW_MS


async def test_a_flushed_script_cache_is_reloaded(limiter_redis: Redis) -> None:
    """A Redis restart or SCRIPT FLUSH drops the cached script; the limiter must reload
    it, not fall back to memory for good."""
    limiter = RateLimiter(times=5, seconds=60)
    key = f"{PREFIX}:noscript"
    await limiter_redis.script_flush()

    assert await limiter._check_limit(key) == 0  # noqa: SLF001
    assert await limiter_redis.get(key) == "1"


async def test_concurrent_calls_never_exceed_the_limit(limiter_redis: Redis) -> None:
    limiter = RateLimiter(times=3, seconds=60)
    key = f"{PREFIX}:burst"

    results = await asyncio.gather(
        *(limiter._check_limit(key) for _ in range(10))  # noqa: SLF001
    )

    assert sum(result == 0 for result in results) == 3
    assert await limiter_redis.get(key) == "3"


async def test_a_sustained_out_of_memory_is_reported_once(
    limiter_redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under OOM the script fails only at INCR or SET, so a refused call succeeds while
    every admitted one degrades. Were the refusal read as recovery, the cooldown
    would never hold."""
    capture = MagicMock()
    monkeypatch.setattr(
        "src.core.redis.degradation.sentry_sdk.capture_message", capture
    )
    limiter = RateLimiter(times=1, seconds=60)
    full = f"{PREFIX}:oom-full"
    assert await limiter._check_limit(full) == 0  # noqa: SLF001
    original = (await limiter_redis.config_get("maxmemory"))["maxmemory"]
    await limiter_redis.config_set("maxmemory", 1)
    try:
        for attempt in range(2):
            await limiter._check_limit(f"{PREFIX}:oom-fresh-{attempt}")  # noqa: SLF001
            assert await limiter._check_limit(full) > 0  # noqa: SLF001
    finally:
        await limiter_redis.config_set("maxmemory", original)

    capture.assert_called_once()
    assert capture.call_args.kwargs["tags"]["redis.error"] == "OutOfMemoryError"


async def test_a_refused_call_never_answers_zero(limiter_redis: Redis) -> None:
    """Zero is the admitted answer, and PTTL reads 0 in a key's last millisecond: a
    refusal answering 0 would let the request through uncounted. OOM keeps the
    expired window from being rewritten, so every answer here is a refusal."""
    # The window outlasts a slow runner's round trips, so the key is still there
    # when the refusals start, and is short enough to poll down to its end.
    limiter = RateLimiter(times=1, milliseconds=200)
    key = f"{PREFIX}:last-millisecond"
    answers: list[int] = []
    original = (await limiter_redis.config_get("maxmemory"))["maxmemory"]
    assert await limiter._eval_redis_limit(key) == 0  # noqa: SLF001
    await limiter_redis.config_set("maxmemory", 1)
    try:
        with pytest.raises(redis_exc.OutOfMemoryError):
            while True:
                answers.append(await limiter._eval_redis_limit(key))  # noqa: SLF001
    finally:
        await limiter_redis.config_set("maxmemory", original)

    assert answers
    assert min(answers) >= 1


async def endpoint() -> None:
    return None


async def test_two_limits_on_one_route_keep_windows_of_their_own(
    limiter_redis: Redis,
) -> None:
    """On one key every request would count twice, and the window that came first would
    set the lifetime of both."""
    refused = AsyncMock()
    burst = RateLimiter(times=2, seconds=1, callback=refused)
    hourly = RateLimiter(times=3, hours=1, callback=refused)
    request = build_request(endpoint=endpoint)

    for _ in range(2):
        await burst(request, Response())
        await hourly(request, Response())

    refused.assert_not_awaited()
    [hourly_key] = await limiter_redis.keys(f"{PREFIX}:*:3/3600000")
    assert await limiter_redis.get(hourly_key) == "2"
    assert await limiter_redis.pttl(hourly_key) > WINDOW_MS
