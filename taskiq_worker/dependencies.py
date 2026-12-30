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


class _ProcessRedis:
    """One Redis client per worker process, opened on first use; the broker shutdown
    hook closes it."""

    def __init__(self) -> None:
        self.client: Redis | None = None

    def get(self, url: str) -> Redis:
        if self.client is None:
            self.client = create_redis_client(url)
        return self.client

    async def close(self) -> None:
        if self.client is not None:
            await self.client.aclose()
            self.client = None


_tasks_redis = _ProcessRedis()
_marker_redis = _ProcessRedis()
_cache_redis = _ProcessRedis()

close_tasks_redis_client = _tasks_redis.close
close_marker_redis_client = _marker_redis.close
# A borrowed tasks client is left alone.
close_cache_redis_client = _cache_redis.close


def get_tasks_redis_singleton() -> Redis:
    return _tasks_redis.get(config.redis.dsn)


async def get_tasks_redis_client() -> AsyncGenerator[Redis]:
    yield get_tasks_redis_singleton()


def get_marker_redis_singleton() -> Redis:
    """The receiver's client, on the broker's database."""
    return _marker_redis.get(config.redis.tasks_dsn)


def get_cache_redis_singleton() -> Redis:
    """The tasks client, or one of its own when CACHE_REDIS_URL moves the cache, so
    task-side invalidations reach the instance the API caches on."""
    url = config.cache.dedicated_redis_url
    return get_tasks_redis_singleton() if url is None else _cache_redis.get(url)
