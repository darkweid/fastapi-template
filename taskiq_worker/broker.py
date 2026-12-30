from taskiq import InMemoryBroker
from taskiq.abc.broker import AsyncBroker
from taskiq.serializers import JSONSerializer
from taskiq_redis import ListRedisScheduleSource

from src.main.config import config
from taskiq_worker.middlewares import RetryMiddleware, SentryMiddleware
from taskiq_worker.stream_broker import ReconnectingStreamBroker

# taskiq_redis never removes acked entries, so MAXLEN is the only bound of the
# stream. It also trims unacked ones, so it stays above any backlog a worker
# outage can build.
STREAM_MAXLEN = 100_000

RETRY_DELAY_SECONDS = 60

# How long a delivered, unacked message waits before another worker reclaims it.
# The receiver's running claim is sized against it.
STREAM_IDLE_TIMEOUT_SECONDS = 600

# --max-async-tasks of the worker command. A larger read leaves the rest waiting
# in the process that made it, out of reach of an idle one until the reclaim
# above.
STREAM_READ_COUNT = 20


class RetryScheduleSource(ListRedisScheduleSource):
    # ListRedisScheduleSource never disconnects the pool it opens.
    async def shutdown(self) -> None:
        await super().shutdown()
        await self._connection_pool.disconnect()


def create_retry_schedule_source() -> RetryScheduleSource:
    # taskiq_redis defaults to pickle, which runs code of whoever can write to
    # Redis.
    return RetryScheduleSource(config.redis.tasks_dsn, serializer=JSONSerializer())


# RetryMiddleware writes retries to it and the scheduler fires them when due.
retry_schedule_source: RetryScheduleSource | None = (
    None if config.app.TESTING else create_retry_schedule_source()
)


def create_production_broker() -> AsyncBroker:
    """No result backend: nothing reads task results. A project that does attaches a
    RedisAsyncResultBackend here."""
    stream_broker = ReconnectingStreamBroker(
        url=config.redis.tasks_dsn,
        maxlen=STREAM_MAXLEN,
        approximate=True,
        idle_timeout=STREAM_IDLE_TIMEOUT_SECONDS * 1000,
        xread_count=STREAM_READ_COUNT,
        # Where a new group starts. The default is the newest message, which
        # skips all that was sent before the first worker started or after Redis
        # lost its data.
        consumer_id="0",
    )
    # Without a schedule source the broker ignores the `delay` label and every
    # retry fires back-to-back, so delayed retries need a running scheduler.
    stream_broker.add_middlewares(
        RetryMiddleware(
            default_retry_count=3,
            default_delay=RETRY_DELAY_SECONDS,
            use_jitter=True,
            schedule_source=retry_schedule_source or create_retry_schedule_source(),
        ),
        SentryMiddleware(),
    )
    return stream_broker


def create_test_broker() -> AsyncBroker:
    return InMemoryBroker(await_inplace=True)


broker: AsyncBroker = (
    create_test_broker() if config.app.TESTING else create_production_broker()
)
