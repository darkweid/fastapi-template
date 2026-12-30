"""Worker liveness: a heartbeat each worker process writes and the healthcheck reads.

taskiq restarts a dead worker process for ever, so a worker that crashes on every
start keeps its container running. `python -m taskiq_worker.worker_heartbeat` exits
0 while every one of the `WORKER_PROCESSES` processes has a fresh heartbeat.

The heartbeat is a file and not a Redis key: a Redis that is away or full says
nothing about this container, whose processes wait for it. It is written from the
event loop, so a loop that hangs stops it.
"""

import asyncio
from multiprocessing import current_process
import os
from pathlib import Path
import sys
import tempfile
import time

from loggers import get_logger

logger = get_logger(__name__)

# In a container a tmpfs that a restart empties, so no heartbeat outlives the
# processes that wrote it. Absent on macOS.
_SHARED_MEMORY = Path("/dev/shm")
HEARTBEAT_DIR = (
    _SHARED_MEMORY if _SHARED_MEMORY.is_dir() else Path(tempfile.gettempdir())
)

BEAT_INTERVAL_SECONDS = 5
# How long a process has to listen before its first heartbeat: longer than one that
# starts and then fails on its first messages lives.
MIN_UPTIME_SECONDS = 15
HEARTBEAT_MAX_AGE_SECONDS = 30


def heartbeat_file(process_name: str) -> Path:
    return HEARTBEAT_DIR / f"taskiq-heartbeat-{process_name}"


async def keep_heartbeat() -> None:
    """Beat until cancelled. taskiq names its processes `worker-0`, `worker-1`, ...
    and gives a restarted one the name of the one it replaces."""
    path = heartbeat_file(current_process().name)
    await asyncio.sleep(MIN_UPTIME_SECONDS)
    while True:
        try:
            path.touch()
        except OSError as error:
            logger.warning("Heartbeat not written: %s", error)
        await asyncio.sleep(BEAT_INTERVAL_SECONDS)


def silent_processes(count: int) -> list[str]:
    names = [f"worker-{slot}" for slot in range(count)]
    return [name for name in names if not _is_beating(name)]


def _is_beating(process_name: str) -> bool:
    try:
        age = time.time() - heartbeat_file(process_name).stat().st_mtime
    except FileNotFoundError:
        return False
    return 0 <= age < HEARTBEAT_MAX_AGE_SECONDS


def main() -> None:
    count = int(os.environ["WORKER_PROCESSES"])
    if count < 1:
        # taskiq starts with no process at all, and nothing is silent among none.
        sys.exit(f"WORKER_PROCESSES is {count}: no process takes tasks")
    silent = silent_processes(count)
    if silent:
        sys.exit(f"no fresh heartbeat from {', '.join(silent)}")


if __name__ == "__main__":
    main()
