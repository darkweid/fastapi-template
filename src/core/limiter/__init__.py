from collections.abc import Awaitable, Callable
from ipaddress import ip_network
from math import ceil

from fastapi import Request, Response
import redis.asyncio as aredis

from loggers import get_logger
from src.core.errors.describe import describe_error
from src.core.errors.exceptions import TooManyRequestsException
from src.core.limiter.script import lua_script
from src.core.request_ip import get_client_ip

logger = get_logger(__name__)


async def default_identifier(request: Request) -> str:
    """
    Buckets by client address alone: an IPv4 one as it is, an IPv6 one by its /64,
    the smallest network a subscriber gets, who picks any address inside it.

    `RateLimiter` appends the endpoint's qualified name to the key, so two
    routes never share a budget. The concrete path is left out on purpose: it
    carries path ids, and keying on it would give a guest a fresh budget for
    every `/items/{id}`, leaving enumeration unthrottled.

    Reads the peer address only. `TrustedProxyHeadersMiddleware` has already
    resolved `X-Forwarded-For` against `TRUST_PROXY_HOSTS`; reading the header
    here again would take the attacker-controlled left edge of the chain and
    hand out a fresh limit bucket per request.
    """
    client_ip = get_client_ip(request)
    if client_ip is None:
        return "unknown"
    if ":" in client_ip:
        return str(ip_network((client_ip, 64), strict=False))
    return client_ip


async def http_default_callback(
    request: Request, response: Response, pexpire: int
) -> None:
    """
    Default callback for rate-limited responses. Raises TooManyRequestsException with retry_after.
    """
    expire_seconds = ceil(pexpire / 1000)
    raise TooManyRequestsException(
        message="Too Many Requests",
        retry_after=expire_seconds,
    )


class FastAPILimiter:
    """
    Singleton-style rate limiter setup using Redis Lua scripting.
    Should be initialized once at application startup.
    """

    redis: aredis.Redis | None = None
    prefix: str = "limiter"
    lua_sha: str | None = None
    identifier: Callable[[Request], Awaitable[str]] = default_identifier
    http_callback: Callable[[Request, Response, int], Awaitable[None]] = (
        http_default_callback
    )
    lua_script: str = lua_script

    @classmethod
    async def init(
        cls,
        redis_client: aredis.Redis,
        prefix: str | None = None,
        identifier: Callable[[Request], Awaitable[str]] | None = None,
        http_callback: None | (
            Callable[[Request, Response, int], Awaitable[None]]
        ) = None,
    ) -> None:
        """
        Stores the shared Redis client, identifier and callback, then loads the
        Lua script and keeps its SHA for evalsha.

        The client is passed in rather than built from a DSN: the application
        already owns one on app.state, and a second pool would double the
        connections for no gain.
        """
        cls.redis = redis_client
        cls.prefix = prefix or cls.prefix
        cls.identifier = identifier or cls.identifier
        cls.http_callback = http_callback or cls.http_callback

        try:
            cls.lua_sha = await redis_client.script_load(cls.lua_script)
        except Exception as e:
            logger.error(f"Failed to load Lua script: {describe_error(e)}")
            raise RuntimeError(
                f"Failed to load Lua script: {describe_error(e)}"
            ) from None

        logger.info("Rate limiter started successfully.")

    @classmethod
    async def close(cls) -> None:
        """
        Clears the limiter state.

        The Redis client belongs to the application lifecycle, which closes it
        after every consumer has stopped; closing it here would pull it out from
        under the cache.
        """
        cls.redis = None
        cls.lua_sha = None
        logger.info("Rate limiter stopped.")

    @classmethod
    def is_initialized(cls) -> bool:
        """
        Returns whether the limiter was properly initialized.
        """
        return cls.redis is not None and cls.lua_sha is not None
