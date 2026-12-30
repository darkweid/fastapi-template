from ipaddress import ip_network
from math import ceil
from pathlib import Path

from fastapi import Request, Response
import redis.asyncio as aredis

from loggers import get_logger
from src.core.errors.describe import describe_error
from src.core.errors.exceptions import TooManyRequestsException
from src.core.request_ip import get_client_ip

logger = get_logger(__name__)


async def default_identifier(request: Request) -> str:
    """Buckets by client address: an IPv6 one by its /64, the smallest network a
    subscriber gets, who picks any address inside it.

    Reads the peer address, never `X-Forwarded-For`: `TrustedProxyHeadersMiddleware`
    has resolved the header, whose left edge an attacker controls.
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
    expire_seconds = ceil(pexpire / 1000)
    raise TooManyRequestsException(
        message="Too Many Requests",
        retry_after=expire_seconds,
    )


class FastAPILimiter:
    """Process-wide state, set by `init` at startup."""

    redis: aredis.Redis | None = None
    prefix: str = "limiter"
    lua_sha: str | None = None
    lua_script: str = (
        Path(__file__).with_name("fixed_window.lua").read_text(encoding="utf-8")
    )

    @classmethod
    async def init(cls, redis_client: aredis.Redis, prefix: str | None = None) -> None:
        """The client is passed in: a second pool would double the connections."""
        cls.redis = redis_client
        cls.prefix = prefix or cls.prefix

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
        """The Redis client stays open: the application lifecycle owns it."""
        cls.redis = None
        cls.lua_sha = None
        logger.info("Rate limiter stopped.")

    @classmethod
    def is_initialized(cls) -> bool:
        return cls.redis is not None and cls.lua_sha is not None
