import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
import time
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError
from taskiq import AckableMessage
from taskiq_redis import RedisStreamBroker

from loggers import get_logger
from src.core.errors.describe import describe_error
from src.core.redis.degradation import RedisDegradationReporter
from src.core.redis.outage import is_redis_outage

logger = get_logger(__name__)

RECONNECT_DELAY_SECONDS = 1

# redis-py declares str; this pool does not decode.
StreamEntry = tuple[str, dict[bytes, bytes]]


def _is_missing_group(error: RedisError) -> bool:
    return str(error).startswith("NOGROUP ")


def _is_interrupted_read(error: RedisError) -> bool:
    """The answer to a blocked read when Redis is demoted to a replica."""
    return str(error).startswith("UNBLOCKED ")


def _describe_failed_read(error: RedisError) -> str:
    if _is_missing_group(error):
        return "the consumer group is gone"
    if _is_interrupted_read(error):
        return "Redis interrupted the read, as at a failover"
    return describe_error(error)


class ReconnectingStreamBroker(RedisStreamBroker):
    """
    Keeps listening through a Redis outage and reclaims from the whole backlog.

    `RedisStreamBroker.listen` raises on a dropped connection, which ends the worker
    process and every task running in it. It also starts each XAUTOCLAIM at the
    oldest pending entry, and one call looks at ten times its batch size: enough
    messages that are pending but not yet idle hide every orphan behind them.

    A message whose delivery was lost with the connection stays pending under this
    consumer and comes back at the reclaim. It is not re-read at once: the pending
    entries of this consumer include those of the tasks still running here.

    Reads `queue_name` alone, not `additional_streams`.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._reclaim_cursor: bytes | str = "0-0"
        self._failing_since: float | None = None
        self._degradation = RedisDegradationReporter("worker")

    async def listen(self) -> AsyncGenerator[AckableMessage]:
        while True:
            # Each read is yielded before the next one: a failed reclaim must not
            # drop the messages just read.
            for read in (self._read_new, self._reclaim_idle):
                for message_id, fields in await self._read_or_wait(read):
                    ack = self._ack_generator(message_id, self.queue_name)
                    if b"data" not in fields:
                        # Left pending, it would come back at every reclaim. CRITICAL
                        # reaches Sentry: a renamed field would drop every task here.
                        logger.critical("Dropping stream entry %s: no task", message_id)
                        await self._drop(ack)
                        continue
                    yield AckableMessage(data=fields[b"data"], ack=ack)

    async def _read_or_wait(
        self, read: Callable[[Redis], Awaitable[list[StreamEntry]]]
    ) -> list[StreamEntry]:
        """Nothing, after a delay, when Redis is away or lost the consumer group."""
        try:
            if self._failing_since is not None:
                # A Redis that came back without its data has no group.
                await self._declare_consumer_group()
            async with Redis(connection_pool=self.connection_pool) as redis:
                entries = await read(redis)
        except RedisError as error:
            if not (
                is_redis_outage(error)
                or _is_missing_group(error)
                or _is_interrupted_read(error)
            ):
                raise
            self._on_failed_read(error)
            await asyncio.sleep(RECONNECT_DELAY_SECONDS)
            return []
        self._on_read()
        return entries

    async def _drop(self, ack: Callable[[], Awaitable[None]]) -> None:
        try:
            await ack()
        except RedisError as error:
            if not is_redis_outage(error):
                raise
            # The entry stays pending, and the reclaim brings it back here.
            self._on_failed_read(error)

    async def _read_new(self, redis: Redis) -> list[StreamEntry]:
        streams: Any = await redis.xreadgroup(
            self.consumer_group_name,
            self.consumer_name,
            {self.queue_name: ">"},
            block=self.block,
            count=self.count,
        )
        return [entry for _, entries in streams or [] for entry in entries]

    async def _reclaim_idle(self, redis: Redis) -> list[StreamEntry]:
        reclaimed: Any = await redis.xautoclaim(
            self.queue_name,
            self.consumer_group_name,
            self.consumer_name,
            min_idle_time=self.idle_timeout,
            start_id=self._reclaim_cursor,
            count=self.unacknowledged_batch_size,
        )
        self._reclaim_cursor = reclaimed[0]
        return cast(list[StreamEntry], reclaimed[1])

    def _on_failed_read(self, error: RedisError) -> None:
        self._degradation.report_degraded(error)
        if self._failing_since is None:
            self._failing_since = time.monotonic()
            logger.error(
                "Cannot read tasks from Redis: %s; retrying every %d s",
                _describe_failed_read(error),
                RECONNECT_DELAY_SECONDS,
            )

    def _on_read(self) -> None:
        self._degradation.report_recovered()
        if self._failing_since is not None:
            logger.info(
                "Reading tasks from Redis again after %.0f s",
                time.monotonic() - self._failing_since,
            )
            self._failing_since = None
