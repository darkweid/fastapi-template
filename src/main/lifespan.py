from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI

from loggers import get_logger
from src.core.cache.lifecycle import (
    on_cache_shutdown,
    on_cache_startup,
    open_cache_redis_client,
)
from src.core.http.client import close_http_clients
from src.core.limiter import FastAPILimiter
from src.core.redis.core import create_redis_client
from src.core.redis.lifecycle import verify_redis_client
from src.core.storage.s3.dependencies import build_s3_adapter
from src.main.config import config
from taskiq_worker.broker import broker

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    # Each close is pushed right before its resource starts and is safe on one
    # that never finished starting, so a failure anywhere closes what was
    # opened, in reverse.
    async with AsyncExitStack() as stack:
        redis_client = create_redis_client(connection_url=config.redis.dsn)
        stack.push_async_callback(redis_client.aclose)
        await verify_redis_client(redis_client)
        app.state.redis_client = redis_client

        # The limiter shares the client, and so does the cache unless
        # CACHE_REDIS_URL moves it.
        stack.push_async_callback(FastAPILimiter.close)
        await FastAPILimiter.init(redis_client)
        cache_client = await open_cache_redis_client(stack, redis_client)
        stack.push_async_callback(on_cache_shutdown)
        await on_cache_startup(cache_client)

        # `.kiq()` requires a started broker; the worker CLI starts and stops
        # its own. Pushed before startup, which can fail after it has borrowed a
        # connection.
        if not broker.is_worker_process:
            stack.push_async_callback(broker.shutdown)
            await broker.startup()

        stack.push_async_callback(close_http_clients)
        if config.s3.S3_ENABLED:
            app.state.s3_adapter = await stack.enter_async_context(
                build_s3_adapter(config.s3)
            )

        yield
