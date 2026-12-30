import asyncio
import logging
from unittest.mock import ANY, AsyncMock, MagicMock, call, patch

import pytest
from taskiq import AckableMessage, InMemoryBroker, TaskiqMessage
from taskiq.acks import AckController
from taskiq.receiver import Receiver
from taskiq.result import TaskiqResult

from src.core.request_context import get_request_id
from taskiq_worker import receiver as receiver_module
from taskiq_worker.broker import STREAM_IDLE_TIMEOUT_SECONDS
from taskiq_worker.receiver import (
    CLAIM_RENEW_INTERVAL_SECONDS,
    IDEMPOTENCY_MARKER_TTL_SECONDS,
    MAX_UNKNOWN_TASK_DELIVERIES,
    RELEASE_CLAIM_SCRIPT,
    RENEW_CLAIM_SCRIPT,
    RUNNING_CLAIM_TTL_SECONDS,
    UNKNOWN_TASK_COUNTER_TTL_SECONDS,
    IdempotencyReceiver,
    build_idempotency_marker_key,
    build_running_claim_key,
    build_unknown_task_key,
)
from tests.fakes.redis import InMemoryRedis
from tests.helpers.logs import capture_logger

SHRUNK_TTL_SECONDS = 20


def make_receiver(marker_client: AsyncMock) -> IdempotencyReceiver:
    receiver = IdempotencyReceiver(broker=InMemoryBroker(), run_startup=False)
    receiver._marker_client = marker_client  # noqa: SLF001
    return receiver


def make_message(task_id: str = "row-uuid") -> TaskiqMessage:
    return TaskiqMessage(
        task_id=task_id, task_name="probe", labels={}, args=[], kwargs={}
    )


def success_result() -> TaskiqResult:
    return TaskiqResult(is_err=False, return_value=None, execution_time=0.0)


def error_result() -> TaskiqResult:
    return TaskiqResult(
        is_err=True, return_value=None, execution_time=0.0, error=RuntimeError("x")
    )


async def test_marker_present_skips_execution() -> None:
    client = InMemoryRedis()
    await client.set(build_idempotency_marker_key("row-uuid"), "1")
    receiver = make_receiver(client)  # type: ignore[arg-type]

    with patch.object(Receiver, "run_task", new=AsyncMock()) as super_run:
        result = await receiver.run_task(MagicMock(), make_message())

    super_run.assert_not_awaited()
    assert result.is_err is False
    # The claim taken to read the marker safely is given back.
    assert await client.exists(build_running_claim_key("row-uuid")) == 0


class OriginalFinishesBeforeTheClaim(InMemoryRedis):
    """The first delivery completes - marker written, claim released - while the
    duplicate is on its way to take the claim."""

    async def set(self, key: str | bytes, value: object, **kwargs: object) -> bool:
        if kwargs.get("nx") and not getattr(self, "_finished", False):
            self._finished = True
            await super().set(build_idempotency_marker_key("row-uuid"), "1")
            await super().delete(build_running_claim_key("row-uuid"))
        return await super().set(key, value, **kwargs)  # type: ignore[arg-type]


async def test_a_run_finishing_just_before_the_claim_is_not_repeated() -> None:
    """Reading the marker before claiming would miss one written in between and
    then find the claim free, so the task would run a second time."""
    receiver = make_receiver(OriginalFinishesBeforeTheClaim())  # type: ignore[arg-type]

    with patch.object(Receiver, "run_task", new=AsyncMock()) as super_run:
        await receiver.run_task(MagicMock(), make_message())

    super_run.assert_not_awaited()


async def test_success_sets_marker_with_ttl() -> None:
    client = AsyncMock()
    client.get = AsyncMock(return_value=None)
    receiver = make_receiver(client)

    with patch.object(
        Receiver, "run_task", new=AsyncMock(return_value=success_result())
    ):
        await receiver.run_task(MagicMock(), make_message(task_id="abc"))

    client.set.assert_has_awaits(
        [
            call(
                build_running_claim_key("abc"),
                ANY,
                ex=RUNNING_CLAIM_TTL_SECONDS,
                nx=True,
            ),
            call(
                build_idempotency_marker_key("abc"),
                "1",
                ex=IDEMPOTENCY_MARKER_TTL_SECONDS,
            ),
        ]
    )
    token = client.set.await_args_list[0].args[1]
    client.eval.assert_awaited_once_with(
        RELEASE_CLAIM_SCRIPT, 1, build_running_claim_key("abc"), token
    )


async def test_error_result_sets_no_marker() -> None:
    client = AsyncMock()
    client.get = AsyncMock(return_value=None)
    receiver = make_receiver(client)

    with patch.object(Receiver, "run_task", new=AsyncMock(return_value=error_result())):
        result = await receiver.run_task(MagicMock(), make_message(task_id="abc"))

    assert result.is_err is True
    marker_key = build_idempotency_marker_key("abc")
    assert all(awaited.args[0] != marker_key for awaited in client.set.await_args_list)
    # Released, so a retry of the failed run is not taken for a duplicate.
    token = client.set.await_args_list[0].args[1]
    client.eval.assert_awaited_once_with(
        RELEASE_CLAIM_SCRIPT, 1, build_running_claim_key("abc"), token
    )


async def test_redis_get_failure_fails_open() -> None:
    client = AsyncMock()
    client.get = AsyncMock(side_effect=ConnectionError("redis down"))
    receiver = make_receiver(client)

    with patch.object(
        Receiver, "run_task", new=AsyncMock(return_value=success_result())
    ) as super_run:
        result = await receiver.run_task(MagicMock(), make_message())

    super_run.assert_awaited_once()
    assert result.is_err is False


async def test_redis_set_failure_does_not_break_result() -> None:
    client = AsyncMock()
    client.get = AsyncMock(return_value=None)
    client.set = AsyncMock(side_effect=ConnectionError("redis down"))
    receiver = make_receiver(client)

    with patch.object(
        Receiver, "run_task", new=AsyncMock(return_value=success_result())
    ):
        result = await receiver.run_task(MagicMock(), make_message())

    assert result.is_err is False


async def test_a_concurrent_second_delivery_is_skipped() -> None:
    """The outbox sweeper can republish a row whose after-commit publish already
    went out; both deliveries carry the row id and must not both run."""
    started, release = asyncio.Event(), asyncio.Event()
    runs = 0

    async def slow_run(*_args: object, **_kwargs: object) -> TaskiqResult:
        nonlocal runs
        runs += 1
        started.set()
        await release.wait()
        return success_result()

    client = InMemoryRedis()
    receiver = make_receiver(client)  # type: ignore[arg-type]
    other_process = make_receiver(client)  # type: ignore[arg-type]

    with patch.object(Receiver, "run_task", new=slow_run):
        first = asyncio.create_task(receiver.run_task(MagicMock(), make_message()))
        await started.wait()
        second = await other_process.run_task(MagicMock(), make_message())
        release.set()
        await first

    assert runs == 1
    assert second.is_err is False


async def test_a_message_reclaimed_while_it_runs_here_is_left_unacked() -> None:
    """A Redis outage outlasts the claim, and the first reclaim after it may hand
    this process the message of a task it is still running."""
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_run(*_args: object, **_kwargs: object) -> TaskiqResult:
        started.set()
        await release.wait()
        return success_result()

    client = InMemoryRedis()
    receiver = make_receiver(client)  # type: ignore[arg-type]
    ack = AsyncMock()
    reclaimed = AckController(ack)

    with patch.object(Receiver, "run_task", side_effect=slow_run) as super_run:
        first = asyncio.create_task(receiver.run_task(MagicMock(), make_message()))
        await started.wait()
        await client.delete(build_running_claim_key("row-uuid"))
        await receiver.run_task(MagicMock(), make_message(), reclaimed)
        release.set()
        await first
    await reclaimed.ack()

    super_run.assert_called_once()
    ack.assert_not_awaited()


async def test_a_redelivery_after_a_failed_run_executes_again() -> None:
    client = InMemoryRedis()
    receiver = make_receiver(client)  # type: ignore[arg-type]

    with patch.object(
        Receiver,
        "run_task",
        new=AsyncMock(side_effect=[error_result(), success_result()]),
    ) as super_run:
        await receiver.run_task(MagicMock(), make_message())
        await receiver.run_task(MagicMock(), make_message())

    assert super_run.await_count == 2


def test_the_claim_is_renewed_in_time_and_lapses_before_the_reclaim() -> None:
    """A renewal slower than the TTL lets a second delivery run beside a live one;
    a claim outliving the reclaim timeout makes a crashed worker's message be
    skipped and acked - the task lost rather than duplicated."""
    assert CLAIM_RENEW_INTERVAL_SECONDS * 2 < RUNNING_CLAIM_TTL_SECONDS
    assert RUNNING_CLAIM_TTL_SECONDS < STREAM_IDLE_TIMEOUT_SECONDS


class RenewalProbe(InMemoryRedis):
    """Lets a run wait until the heartbeat next renewed, whatever the result."""

    def __init__(self) -> None:
        super().__init__()
        self._renewed = asyncio.Event()

    async def eval(self, script: str, numkeys: int, *keys_and_args: object) -> object:
        result = await super().eval(script, numkeys, *keys_and_args)
        if script == RENEW_CLAIM_SCRIPT:
            self._renewed.set()
        return result

    async def wait_for_renewal(self) -> None:
        self._renewed.clear()
        await asyncio.wait_for(self._renewed.wait(), timeout=10)


async def test_a_long_run_keeps_renewing_its_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task may run for longer than one TTL; without renewal its claim would
    lapse mid-run and let a duplicate delivery start beside it."""
    monkeypatch.setattr(receiver_module, "CLAIM_RENEW_INTERVAL_SECONDS", 0)
    client = RenewalProbe()
    receiver = make_receiver(client)  # type: ignore[arg-type]
    claim_key = build_running_claim_key("row-uuid")
    renewals: list[int] = []

    async def long_run(*_args: object, **_kwargs: object) -> TaskiqResult:
        await client.expire(claim_key, SHRUNK_TTL_SECONDS)
        await client.wait_for_renewal()
        renewals.append(await client.ttl(claim_key))
        return success_result()

    with patch.object(Receiver, "run_task", new=long_run):
        await receiver.run_task(MagicMock(), make_message())

    assert len(renewals) == 1
    assert SHRUNK_TTL_SECONDS < renewals[0] <= RUNNING_CLAIM_TTL_SECONDS
    assert await client.exists(claim_key) == 0


async def test_a_lapsed_claim_is_taken_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """After an outage longer than the claim another process would start the task
    beside the run that is still alive."""
    monkeypatch.setattr(receiver_module, "CLAIM_RENEW_INTERVAL_SECONDS", 0)
    client = RenewalProbe()
    receiver = make_receiver(client)  # type: ignore[arg-type]
    claim_key = build_running_claim_key("row-uuid")

    async def outlive_the_claim(*_args: object, **_kwargs: object) -> TaskiqResult:
        token = await client.get(claim_key)
        await client.delete(claim_key)
        await client.wait_for_renewal()
        assert await client.get(claim_key) == token
        assert 0 < await client.ttl(claim_key) <= RUNNING_CLAIM_TTL_SECONDS
        return success_result()

    with patch.object(Receiver, "run_task", new=outlive_the_claim):
        await receiver.run_task(MagicMock(), make_message())

    assert await client.exists(claim_key) == 0


async def test_garbage_is_acked_once() -> None:
    """Left unacked it comes back at every reclaim; parsed a second time by the
    unknown-task path it could be acked or counted twice."""
    ack = AsyncMock()
    client = InMemoryRedis()
    receiver = make_receiver(client)  # type: ignore[arg-type]

    await receiver.callback(AckableMessage(data=b"\xff not a message", ack=ack))

    ack.assert_awaited_once_with()


async def test_a_late_renewal_does_not_extend_a_successor_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(receiver_module, "CLAIM_RENEW_INTERVAL_SECONDS", 0)
    client = RenewalProbe()
    receiver = make_receiver(client)  # type: ignore[arg-type]
    claim_key = build_running_claim_key("row-uuid")

    async def lose_the_claim(*_args: object, **_kwargs: object) -> TaskiqResult:
        await client.set(claim_key, "successor-token", ex=SHRUNK_TTL_SECONDS)
        await client.wait_for_renewal()
        return error_result()

    with patch.object(Receiver, "run_task", new=lose_the_claim):
        await receiver.run_task(MagicMock(), make_message())

    assert await client.get(claim_key) == "successor-token"
    assert 0 < await client.ttl(claim_key) <= SHRUNK_TTL_SECONDS


async def test_a_delivery_that_finds_a_live_claim_is_left_unacked() -> None:
    """It may be the stream reclaiming the entry the claim holder still runs;
    acked, the entry would be lost if that worker then crashed."""
    client = InMemoryRedis()
    await client.set(build_running_claim_key("row-uuid"), "holder-token", ex=60)
    receiver = make_receiver(client)  # type: ignore[arg-type]
    ack = AsyncMock()
    ack_controller = AckController(ack)

    with patch.object(Receiver, "run_task", new=AsyncMock()) as super_run:
        await receiver.run_task(MagicMock(), make_message(), ack_controller)
    await ack_controller.ack()

    super_run.assert_not_awaited()
    ack.assert_not_awaited()


async def test_a_delivery_of_a_completed_task_is_acked() -> None:
    client = InMemoryRedis()
    await client.set(build_idempotency_marker_key("row-uuid"), "1")
    receiver = make_receiver(client)  # type: ignore[arg-type]
    ack = AsyncMock()
    ack_controller = AckController(ack)

    await receiver.run_task(MagicMock(), make_message(), ack_controller)
    await ack_controller.ack()

    ack.assert_awaited_once()


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    capture = MagicMock()
    monkeypatch.setattr(receiver_module.sentry_sdk, "capture_message", capture)
    return capture


def delivery(
    receiver: IdempotencyReceiver, ack: AsyncMock, *, task_name: str = "next_release"
) -> AckableMessage:
    message = TaskiqMessage(
        task_id="row-uuid",
        task_name=task_name,
        labels={},
        args=["secret@example.com"],
        kwargs={},
    )
    return AckableMessage(
        data=receiver.broker.formatter.dumps(message).message, ack=ack
    )


async def test_an_unknown_task_waits_for_a_worker_that_knows_it(
    captured: MagicMock,
) -> None:
    """taskiq acks it at once: during a deploy the old worker dropped the tasks of
    the new release."""
    client = InMemoryRedis()
    receiver = make_receiver(client)  # type: ignore[arg-type]
    ack = AsyncMock()

    for _ in range(MAX_UNKNOWN_TASK_DELIVERIES - 1):
        await receiver.callback(delivery(receiver, ack))

    ack.assert_not_awaited()
    captured.assert_called_once()
    assert await client.ttl(build_unknown_task_key("row-uuid")) == (
        UNKNOWN_TASK_COUNTER_TTL_SECONDS
    )

    receiver.broker.register_task(executed := AsyncMock(), task_name="next_release")
    await receiver.callback(delivery(receiver, ack))

    executed.assert_awaited_once_with("secret@example.com")
    ack.assert_awaited_once()


async def test_an_unknown_task_is_dropped_and_reported_at_its_bound(
    captured: MagicMock, caplog: pytest.LogCaptureFixture
) -> None:
    receiver = make_receiver(InMemoryRedis())  # type: ignore[arg-type]
    ack = AsyncMock()

    with capture_logger(caplog, receiver_module.logger):
        for _ in range(MAX_UNKNOWN_TASK_DELIVERIES):
            await receiver.callback(delivery(receiver, ack))

    ack.assert_awaited_once()
    assert [seen.kwargs["level"] for seen in captured.call_args_list] == [
        "warning",
        "error",
    ]
    assert caplog.records[-1].levelno == logging.ERROR
    assert "row-uuid" in caplog.text
    assert "next_release" in caplog.text
    assert "secret@example.com" not in caplog.text


async def test_an_unknown_task_nobody_could_count_stays_in_the_stream(
    captured: MagicMock,
) -> None:
    client = InMemoryRedis()
    receiver = make_receiver(client)  # type: ignore[arg-type]
    ack = AsyncMock()

    client.fail_next_commands()
    await receiver.callback(delivery(receiver, ack))

    ack.assert_not_awaited()


def test_the_unknown_task_counter_outlives_its_deliveries() -> None:
    """A counter that lapsed between two reclaims would never reach the bound."""
    assert UNKNOWN_TASK_COUNTER_TTL_SECONDS > 2 * STREAM_IDLE_TIMEOUT_SECONDS


async def test_a_log_line_of_a_task_carries_its_id() -> None:
    """Twenty tasks of one process interleave in its log."""
    receiver = make_receiver(InMemoryRedis())  # type: ignore[arg-type]
    seen: list[str | None] = []

    async def record_id(_address: str) -> None:
        seen.append(get_request_id())

    receiver.broker.register_task(record_id, task_name="probe")
    await receiver.callback(delivery(receiver, AsyncMock(), task_name="probe"))

    assert seen == ["row-uuid"]
    assert get_request_id() is None
