"""Scheduler liveness: a heartbeat the scheduler writes and its healthcheck reads.

The scheduler asks every source for its schedules once a minute, so a source that
writes a key on each ask proves that the loop runs. `python -m
taskiq_worker.heartbeat` exits 0 while the key is fresh. It names the container, so
a new scheduler cannot pass on its predecessor's.
"""

import asyncio
import socket
import sys

from redis.asyncio import Redis
from taskiq import ScheduledTask
from taskiq.abc.schedule_source import ScheduleSource

from src.main.config import config

HEARTBEAT_KEY_PREFIX = "taskiq:scheduler:heartbeat"
# One late update of the scheduler's 60-second ones is tolerated, two are not.
HEARTBEAT_TTL_SECONDS = 150


def heartbeat_key(hostname: str | None = None) -> str:
    return f"{HEARTBEAT_KEY_PREFIX}:{hostname or socket.gethostname()}"


class HeartbeatScheduleSource(ScheduleSource):
    """Contributes no schedules; each ask for them refreshes the heartbeat. taskiq logs
    a failed write and goes on."""

    def __init__(self, redis_url: str) -> None:
        self._redis_url = redis_url
        self._redis: Redis | None = None

    async def startup(self) -> None:
        self._redis = Redis.from_url(self._redis_url)

    async def shutdown(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()

    async def get_schedules(self) -> list[ScheduledTask]:
        if self._redis is None:
            raise RuntimeError("HeartbeatScheduleSource used before startup()")
        await self._redis.set(heartbeat_key(), "alive", ex=HEARTBEAT_TTL_SECONDS)
        return []


async def heartbeat_is_fresh(redis_url: str) -> bool:
    redis = Redis.from_url(redis_url)
    try:
        return bool(await redis.exists(heartbeat_key()))
    finally:
        await redis.aclose()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(heartbeat_is_fresh(config.redis.tasks_dsn)) else 1)
