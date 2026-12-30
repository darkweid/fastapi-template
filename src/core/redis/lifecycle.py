from redis.asyncio import Redis

from loggers import get_logger

logger = get_logger(__name__)


async def verify_redis_client(redis_client: Redis) -> None:
    """An unreachable Redis must fail startup, not every later request. The caller owns
    the client and closes it on failure."""
    if not await redis_client.ping():
        raise RuntimeError("Redis ping failed during startup")
    logger.info("Redis connection verified.")
