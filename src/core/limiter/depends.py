from collections.abc import Awaitable, Callable
import time
from typing import ClassVar

from fastapi import Request, Response
import redis.exceptions as redisExc

from loggers import get_logger
from src.core.errors.describe import describe_error, scrub
from src.core.limiter import (
    FastAPILimiter,
    default_identifier,
    http_default_callback,
)
from src.core.limiter.fallback import InMemoryWindows
from src.core.redis.degradation import RedisDegradationReporter, name_redis_problem

logger = get_logger(__name__)


def _current_time_ms() -> int:
    return int(time.monotonic() * 1000)


class RateLimiter:
    """
    Fixed-window rate limiter backed by a Redis Lua script.

    When Redis is unreachable it falls back to a per-process in-memory window,
    so an outage degrades the limit to per-instance instead of removing it, and
    reports itself to Sentry once with a cooldown rather than per request.
    """

    _fallback: ClassVar[InMemoryWindows] = InMemoryWindows()
    _degradation_reporter: ClassVar[RedisDegradationReporter] = (
        RedisDegradationReporter("RateLimiter")
    )

    def __init__(
        self,
        times: int = 1,
        milliseconds: int = 0,
        seconds: int = 0,
        minutes: int = 0,
        hours: int = 0,
        identifier: Callable[[Request], Awaitable[str]] = default_identifier,
        callback: Callable[
            [Request, Response, int], Awaitable[None]
        ] = http_default_callback,
    ) -> None:
        """
        The four duration arguments add up into one window, so
        `seconds=30, minutes=1` is a 90-second window rather than a conflict.
        `identifier` decides what the limit counts: the default buckets by
        client IP, and a realm's `principal_id_from_access_token` buckets
        per authenticated principal instead.
        """
        if times < 1:
            raise ValueError("Rate limiter must admit at least 1 call per window.")
        if min(milliseconds, seconds, minutes, hours) < 0:
            raise ValueError("Rate limiter window cannot have a negative part.")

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

    def _check_limit_with_fallback(
        self, key: str, redis_error: redisExc.RedisError
    ) -> int:
        logger.error(
            "[RateLimiter] %s: %s. Using in-memory fallback limiter.",
            name_redis_problem(redis_error),
            describe_error(redis_error),
        )
        self._degradation_reporter.report_degraded(redis_error)
        try:
            return self._fallback.hit(
                key,
                times=self.times,
                window_ms=self.milliseconds,
                now_ms=_current_time_ms(),
            )
        except Exception as error:
            logger.error(
                "[RateLimiter] In-memory fallback failed. Allowing request as a security-significant incident.",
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
