from taskiq import InMemoryBroker
from taskiq.abc.broker import AsyncBroker
from taskiq.serializers import JSONSerializer
from taskiq_redis import ListRedisScheduleSource

from src.main.config import config
from taskiq_worker.middlewares import RetryMiddleware, SentryMiddleware
from taskiq_worker.stream_broker import ReconnectingStreamBroker

# taskiq_redis never removes acked entries (XACK only clears the consumer
# group's pending-entries list), so an uncapped stream grows forever. XADD
# MAXLEN is the only bound, but it trims by ID order alone and does not check
# ack state, so it can discard unacknowledged work once the backlog reaches
# this size. Task payloads here are small, so this is set high enough that no
# realistic worker outage or traffic burst should approach it - it guards
# against runaway growth, not against a live backlog.
STREAM_MAXLEN = 100_000

RETRY_DELAY_SECONDS = 60

# How long a delivered, unacked message waits before another worker reclaims it
# (XAUTOCLAIM). taskiq_redis defaults to the same ten minutes; it is spelled out
# because the receiver's running claim is sized against it.
STREAM_IDLE_TIMEOUT_SECONDS = 600

# --max-async-tasks of the worker command. A larger read leaves the rest waiting in
# the process that made it, out of reach of an idle one until the reclaim above.
STREAM_READ_COUNT = 20


class RetryScheduleSource(ListRedisScheduleSource):
    # taskiq_redis opens a connection pool per source and never disconnects
    # it: ListRedisScheduleSource has no shutdown of its own.
    async def shutdown(self) -> None:
        await super().shutdown()
        await self._connection_pool.disconnect()


def create_retry_schedule_source() -> RetryScheduleSource:
    # taskiq_redis defaults to pickle, which runs code of whoever can write to Redis.
    return RetryScheduleSource(config.redis.tasks_dsn, serializer=JSONSerializer())


# Shared by RetryMiddleware (writes one-shot retry schedules) and the
# scheduler (fires them when due). None under TESTING: the in-memory broker
# retries nothing and the scheduler never runs in tests.
retry_schedule_source: RetryScheduleSource | None = (
    None if config.app.TESTING else create_retry_schedule_source()
)


def create_production_broker() -> AsyncBroker:
    """Assemble the Redis Streams broker used outside tests.

    No result backend on purpose: nothing reads task results, so the default
    dummy backend (stores nothing) avoids keeping pickled payloads in Redis.
    Attach a RedisAsyncResultBackend here if a project ever needs results.
    """
    stream_broker = ReconnectingStreamBroker(
        url=config.redis.tasks_dsn,
        maxlen=STREAM_MAXLEN,
        approximate=True,
        idle_timeout=STREAM_IDLE_TIMEOUT_SECONDS * 1000,
        xread_count=STREAM_READ_COUNT,
        # Where a group that does not exist yet starts. The default is the newest
        # message, which skips all that was sent before the first worker started or
        # after Redis lost its data.
        consumer_id="0",
    )
    # Retries are scheduled onto retry_schedule_source at now + delay; without
    # a schedule source the broker ignores the `delay` label and every
    # retry fires back-to-back. Delayed retries therefore require a running
    # scheduler process.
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
    """In-memory broker: .kiq() awaits the task inline, no Redis involved."""
    return InMemoryBroker(await_inplace=True)


broker: AsyncBroker = (
    create_test_broker() if config.app.TESTING else create_production_broker()
)
