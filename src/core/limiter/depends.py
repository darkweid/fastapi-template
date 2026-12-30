from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from threading import Lock
import time
from typing import Annotated, ClassVar

from fastapi import Request, Response
from pydantic import Field
import redis.exceptions as redisExc

from loggers import get_logger
from src.core.errors.describe import describe_error, scrub
from src.core.limiter import FastAPILimiter
from src.core.redis.degradation import RedisDegradationReporter

logger = get_logger(__name__)


def _current_time_ms() -> int:
    return int(time.monotonic() * 1000)


@dataclass(slots=True)
class _InMemoryRateLimitWindow:
    count: int
    expires_at_ms: int


class RateLimiter:
    """
    Fixed-window rate limiter backed by a Redis Lua script.

    When Redis is unreachable it falls back to a per-process in-memory window,
    so an outage degrades the limit to per-instance instead of removing it, and
    reports itself to Sentry once with a cooldown rather than per request.
    """

    _fallback_windows: ClassVar[dict[str, _InMemoryRateLimitWindow]] = {}
    _fallback_lock: ClassVar[Lock] = Lock()
    _fallback_max_entries: ClassVar[int] = (
        100_000  # Around 20-25 MB max for a fallback state
    )
    _degradation_reporter: ClassVar[RedisDegradationReporter] = (
        RedisDegradationReporter("RateLimiter")
    )

    def __init__(
        self,
        times: Annotated[int, Field(ge=1)] = 1,
        milliseconds: Annotated[int, Field(ge=0)] = 0,
        seconds: Annotated[int, Field(ge=0)] = 0,
        minutes: Annotated[int, Field(ge=0)] = 0,
        hours: Annotated[int, Field(ge=0)] = 0,
        identifier: Callable[[Request], Awaitable[str]] = FastAPILimiter.identifier,
        callback: Callable[
            [Request, Response, int], Awaitable[None]
        ] = FastAPILimiter.http_callback,
    ) -> None:
        """
        The four duration arguments add up into one window, so
        `seconds=30, minutes=1` is a 90-second window rather than a conflict.
        `identifier` decides what the limit counts: the default buckets by
        client IP, and a realm's `principal_id_from_access_token` buckets
        per authenticated principal instead.
        """
        if FastAPILimiter.identifier is None or FastAPILimiter.http_callback is None:
            raise RuntimeError("FastAPILimiter must be initialized before use.")

        self.times = times
        self.milliseconds = (
            milliseconds + 1000 * seconds + 60_000 * minutes + 3_600_000 * hours
        )

        if self.milliseconds <= 0:
            raise ValueError("Rate limiter window must be greater than 0ms.")

        self.identifier = identifier
        self.callback = callback

    async def _eval_redis_limit(self, key: str) -> int:
        redis = FastAPILimiter.redis
        if redis is None:
            raise RuntimeError("Redis is not connected.")

        lua_sha = FastAPILimiter.lua_sha
        if lua_sha is None:
            raise RuntimeError("Lua script SHA is not initialized.")

        try:
            eval_result = redis.evalsha(
                lua_sha,
                1,
                key,
                str(self.times),
                str(self.milliseconds),
            )
            result = await eval_result
            return int(result)
        except redisExc.NoScriptError:
            script_result = await redis.script_load(FastAPILimiter.lua_script)
            FastAPILimiter.lua_sha = script_result

            reloaded_lua_sha = FastAPILimiter.lua_sha
            if reloaded_lua_sha is None:
                raise RuntimeError("Failed to load Lua script.") from None

            eval_result = redis.evalsha(
                reloaded_lua_sha,
                1,
                key,
                str(self.times),
                str(self.milliseconds),
            )
            result = await eval_result
            return int(result)

    @classmethod
    def _prune_expired_fallback_windows(cls, now_ms: int) -> None:
        expired_keys = [
            key
            for key, state in cls._fallback_windows.items()
            if state.expires_at_ms <= now_ms
        ]
        for expired_key in expired_keys:
            cls._fallback_windows.pop(expired_key, None)

    @classmethod
    def _evict_oldest_fallback_window(cls) -> None:
        if not cls._fallback_windows:
            return

        oldest_key = min(
            cls._fallback_windows,
            key=lambda key: cls._fallback_windows[key].expires_at_ms,
        )
        cls._fallback_windows.pop(oldest_key, None)

    def _check_limit_in_memory(self, key: str) -> int:
        now_ms = _current_time_ms()
        with self._fallback_lock:
            self._prune_expired_fallback_windows(now_ms)
            state = self._fallback_windows.get(key)

            if state is None:
                if len(self._fallback_windows) >= self._fallback_max_entries:
                    self._evict_oldest_fallback_window()
                    logger.warning(
                        "[RateLimiter] In-memory fallback capacity reached (%s). "
                        "Evicting the oldest window to keep fallback state bounded.",
                        self._fallback_max_entries,
                    )
                self._fallback_windows[key] = _InMemoryRateLimitWindow(
                    count=1,
                    expires_at_ms=now_ms + self.milliseconds,
                )
                return 0

            if state.count + 1 > self.times:
                return max(state.expires_at_ms - now_ms, 1)

            state.count += 1
            return 0

    def _check_limit_with_fallback(
        self, key: str, redis_error: redisExc.RedisError
    ) -> int:
        logger.error(
            "[RateLimiter] Redis unavailable: %s. Using in-memory fallback limiter.",
            describe_error(redis_error),
        )
        self._degradation_reporter.report_degraded(redis_error)
        try:
            return self._check_limit_in_memory(key)
        except Exception as error:
            logger.error(
                "[RateLimiter] Redis unavailable and in-memory fallback failed. Allowing request as a security-significant incident.",
                exc_info=scrub(error),
            )
            return 0

    async def _check_limit(self, key: str) -> int:
        try:
            result = await self._eval_redis_limit(key)
        except (redisExc.ConnectionError, redisExc.RedisError) as exc:
            return self._check_limit_with_fallback(key, exc)
        # Only an admitted call writes (INCR/SET); a refused one reads with GET
        # and PTTL, which an out-of-memory Redis still answers. Recovery counts
        # only once a write went through, or every refusal would close the
        # incident and the next admitted call reopen it.
        if result == 0:
            self._degradation_reporter.report_recovered()
        return result

    async def __call__(self, request: Request, response: Response) -> None:
        """
        Count this request against its bucket, or raise 429 with Retry-After.
        """
        if not FastAPILimiter.is_initialized():
            raise RuntimeError("FastAPILimiter must be initialized before use.")

        rate_key = await self.identifier(request)
        # module.qualname, not bare __name__: two routers both naming an
        # endpoint `create` must not share one rate-limit bucket.
        endpoint = request.scope["endpoint"]
        endpoint_name = f"{endpoint.__module__}.{endpoint.__qualname__}"
        # The limit and the window too: two limiters on one route count apart.
        key = (
            f"{FastAPILimiter.prefix}:{rate_key}:{endpoint_name}"
            f":{self.times}/{self.milliseconds}"
        )
        pexpire = await self._check_limit(key)

        if pexpire != 0:
            logger.info(
                "[RateLimiter] Limit exceeded on %s, retry after %dms",
                endpoint_name,
                pexpire,
            )
            await self.callback(request, response, pexpire)

        return None
