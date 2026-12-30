from collections.abc import AsyncGenerator
from typing import Annotated

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import Context, TaskiqDepends

from src.core.database.session import tasks_async_session
from src.core.redis.core import create_redis_client
from src.main.config import config


async def get_tasks_session() -> AsyncGenerator[AsyncSession]:
    async with tasks_async_session() as session:
        yield session


def is_retry(context: Annotated[Context, TaskiqDepends()]) -> bool:
    """True when RetryMiddleware re-sent this message after a failed run. A redelivery
    after a worker crash carries the same labels and is not one."""
    return int(context.message.labels.get("_retries", 0)) > 0


_tasks_redis_client: Redis | None = None


def get_tasks_redis_singleton() -> Redis:
    """One Redis client per worker process; closed by the broker shutdown hook."""
    global _tasks_redis_client
    if _tasks_redis_client is None:
        _tasks_redis_client = create_redis_client(config.redis.dsn)
    return _tasks_redis_client


async def get_tasks_redis_client() -> AsyncGenerator[Redis]:
    yield get_tasks_redis_singleton()


async def close_tasks_redis_client() -> None:
    global _tasks_redis_client
    if _tasks_redis_client is not None:
        await _tasks_redis_client.aclose()
        _tasks_redis_client = None


_marker_redis_client: Redis | None = None


def get_marker_redis_singleton() -> Redis:
    """The receiver's client, on the broker's database."""
    global _marker_redis_client
    if _marker_redis_client is None:
        _marker_redis_client = create_redis_client(config.redis.tasks_dsn)
    return _marker_redis_client


async def close_marker_redis_client() -> None:
    global _marker_redis_client
    if _marker_redis_client is not None:
        await _marker_redis_client.aclose()
        _marker_redis_client = None


_cache_redis_client: Redis | None = None


def get_cache_redis_singleton() -> Redis:
    """The tasks client, or one of its own when CACHE_REDIS_URL moves the cache, so
    task-side invalidations reach the instance the API caches on."""
    global _cache_redis_client
    url = config.cache.dedicated_redis_url
    if url is None:
        return get_tasks_redis_singleton()
    if _cache_redis_client is None:
        _cache_redis_client = create_redis_client(connection_url=url)
    return _cache_redis_client


async def close_cache_redis_client() -> None:
    """A borrowed tasks client is left alone."""
    global _cache_redis_client
    if _cache_redis_client is not None:
        await _cache_redis_client.aclose()
        _cache_redis_client = None
