import asyncio

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from loggers import get_logger
from src.core.errors.describe import describe_error
from src.core.errors.exceptions import ServiceUnavailableException
from src.system.repositories import SystemRepository
from src.system.schemas import HealthCheckResponse

logger = get_logger(__name__)

# Without it a probe waits out the pool's own 30s timeout on a saturated pool.
POSTGRES_PROBE_TIMEOUT_SECONDS = 2.0

# Redis runs with `noeviction`, so at 100% every write fails: logins, OTPs, task
# enqueues. This leaves monitoring room to act first.
REDIS_MEMORY_DEGRADED_RATIO = 0.9


class ReadinessService:
    """Backs /ready/. It depends on PostgreSQL alone: a Redis outage must not pull every
    instance out of the load balancer."""

    def __init__(self, repository: SystemRepository, session: AsyncSession) -> None:
        self.repository = repository
        self.session = session

    async def ensure_ready(self) -> None:
        """Raises ServiceUnavailableException when PostgreSQL does not answer within the
        probe timeout. `check_postgres` logs the cause."""
        if not await self.check_postgres():
            raise ServiceUnavailableException(
                "Readiness check failed: PostgreSQL is unreachable",
                additional_info={"postgres": False},
            )

    async def check_postgres(self) -> bool:
        try:
            async with asyncio.timeout(POSTGRES_PROBE_TIMEOUT_SECONDS):
                await self.repository.ping(self.session)
            return True
        except Exception as exc:
            logger.warning("Postgres health check failed: %s", describe_error(exc))
            return False


class HealthService:
    """The per-dependency report of /health/.

    No probe reports to Sentry: they run on a timer, so one outage would file an
    event per poll.
    """

    def __init__(self, redis_client: Redis, readiness: ReadinessService) -> None:
        self.redis_client = redis_client
        self.readiness = readiness

    async def get_status(self) -> HealthCheckResponse:
        """Never raises: it must name the broken dependency exactly when one is down."""
        postgres_is_ok = await self.readiness.check_postgres()
        redis_is_ok = await self._check_redis()
        memory_ratio = await self._redis_memory_used_ratio() if redis_is_ok else None
        is_healthy = (
            postgres_is_ok
            and redis_is_ok
            and (memory_ratio is None or memory_ratio < REDIS_MEMORY_DEGRADED_RATIO)
        )
        return HealthCheckResponse(
            status="ok" if is_healthy else "degraded",
            postgres=postgres_is_ok,
            redis=redis_is_ok,
            redis_memory_used_ratio=memory_ratio,
        )

    async def _check_redis(self) -> bool:
        try:
            return bool(await self.redis_client.ping())
        except Exception as exc:
            logger.warning("Redis health check failed: %s", describe_error(exc))
            return False

    async def _redis_memory_used_ratio(self) -> float | None:
        """None without a maxmemory cap, and when INFO cannot be read."""
        try:
            memory = await self.redis_client.info("memory")
            used = int(memory["used_memory"])
            limit = int(memory["maxmemory"])
        except Exception as exc:
            logger.warning("Redis memory check failed: %s", describe_error(exc))
            return None
        if limit <= 0:
            return None
        return round(used / limit, 4)
