import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from taskiq import InMemoryBroker

from taskiq_worker import worker_heartbeat
from taskiq_worker.receiver import IdempotencyReceiver
from taskiq_worker.worker_heartbeat import (
    BEAT_INTERVAL_SECONDS,
    HEARTBEAT_MAX_AGE_SECONDS,
    MIN_UPTIME_SECONDS,
    heartbeat_file,
    keep_heartbeat,
    main,
    silent_processes,
)
from tests.fakes.redis import InMemoryRedis

PROJECT_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def heartbeat_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(worker_heartbeat, "HEARTBEAT_DIR", tmp_path)
    return tmp_path


def beat(name: str, *, age: float = 0) -> None:
    path = heartbeat_file(name)
    path.touch()
    os.utime(path, (time.time() - age,) * 2)


def test_every_process_with_a_fresh_heartbeat_is_healthy() -> None:
    beat("worker-0")
    beat("worker-1", age=HEARTBEAT_MAX_AGE_SECONDS - 5)

    assert silent_processes(2) == []


def test_one_silent_process_of_several_is_named() -> None:
    """The others keep taking tasks, so nothing else shows the lost capacity."""
    beat("worker-0")
    beat("worker-1", age=HEARTBEAT_MAX_AGE_SECONDS + 5)

    assert silent_processes(3) == ["worker-1", "worker-2"]


def test_a_heartbeat_from_the_future_is_not_fresh() -> None:
    """After the clock steps back, a dead process would look alive until the
    clock catches up."""
    beat("worker-0", age=-3600)

    assert silent_processes(1) == ["worker-0"]


class SteppedSleep:
    """Stands in for asyncio.sleep: records each wait and what existed before it."""

    def __init__(self, path: Path, *, steps: int) -> None:
        self.path = path
        self.steps = steps
        self.seen: list[tuple[float, bool]] = []

    async def __call__(self, seconds: float) -> None:
        self.seen.append((seconds, self.path.exists()))
        if len(self.seen) == self.steps:
            raise asyncio.CancelledError


async def test_a_process_beats_only_after_its_minimum_uptime(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process that dies right after its startup would otherwise leave a fresh
    heartbeat at every restart."""
    path = heartbeat_file("MainProcess")
    sleep = SteppedSleep(path, steps=2)
    monkeypatch.setattr(worker_heartbeat.asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await keep_heartbeat()

    assert sleep.seen == [(MIN_UPTIME_SECONDS, False), (BEAT_INTERVAL_SECONDS, True)]


async def test_a_failed_beat_does_not_end_the_heartbeat(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(worker_heartbeat, "HEARTBEAT_DIR", tmp_path / "missing")
    sleep = SteppedSleep(tmp_path, steps=3)
    monkeypatch.setattr(worker_heartbeat.asyncio, "sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        await keep_heartbeat()

    assert len(sleep.seen) == 3


async def test_the_receiver_beats_only_while_it_takes_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Started with the process, the heartbeat would vouch for a worker that hangs
    in its startup and never listens."""
    monkeypatch.setattr(
        "taskiq_worker.receiver.get_marker_redis_singleton", InMemoryRedis
    )
    events: list[str] = []

    async def heartbeat() -> None:
        events.append("beating")
        try:
            await asyncio.Event().wait()
        finally:
            events.append("stopped")

    monkeypatch.setattr("taskiq_worker.receiver.keep_heartbeat", heartbeat)

    class ListeningBroker(InMemoryBroker):
        async def startup(self) -> None:
            events.append("startup")

        async def listen(self):  # type: ignore[no-untyped-def]
            await asyncio.sleep(0)
            events.append("listening")
            return
            yield

    receiver = IdempotencyReceiver(broker=ListeningBroker(), max_async_tasks=1)
    await asyncio.wait_for(receiver.listen(asyncio.Event()), timeout=5)

    assert events == ["startup", "beating", "listening", "stopped"]


@pytest.mark.parametrize("count", ["0", "-1"])
def test_a_worker_without_processes_is_unhealthy(
    count: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """taskiq accepts the number and takes no task."""
    monkeypatch.setenv("WORKER_PROCESSES", count)

    with pytest.raises(SystemExit, match="no process takes tasks"):
        main()


@pytest.mark.parametrize("beating", [True, False])
def test_the_healthcheck_command_answers_by_exit_code(
    beating: bool, tmp_path: Path
) -> None:
    """The command compose runs, in a process of its own; it must stay cheap, so
    it may not pull in the application's settings."""
    if beating:
        beat("worker-0")
    probe = (
        "import sys, pathlib\n"
        "import taskiq_worker.worker_heartbeat as module\n"
        "assert not {'src.main.config', 'taskiq', 'redis'} & set(sys.modules)\n"
        f"module.HEARTBEAT_DIR = pathlib.Path({str(tmp_path)!r})\n"
        "module.main()\n"
    )

    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=PROJECT_ROOT,
        env={"PATH": os.environ["PATH"], "WORKER_PROCESSES": "1"},
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == (0 if beating else 1), result.stderr
    assert ("worker-0" in result.stderr) is not beating
