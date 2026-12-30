"""Worker receiver with at-least-once dedup and a second chance for unknown tasks.

Wired via CLI: `taskiq worker ... --receiver taskiq_worker.receiver:IdempotencyReceiver`.
A middleware cannot do either job: taskiq acks a message of an unknown task
before any middleware runs, and an exception raised in `pre_execute` is not caught
by `Receiver.callback`, so the message would never be acked and the broker would
redeliver it forever.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any, Literal, cast
from uuid import uuid4

import sentry_sdk
from taskiq import AckableMessage
from taskiq.acks import AckController
from taskiq.message import TaskiqMessage
from taskiq.receiver import Receiver
from taskiq.result import TaskiqResult

from loggers import get_logger
from src.core.request_context import request_id_var
from taskiq_worker.dependencies import get_marker_redis_singleton
from taskiq_worker.worker_heartbeat import keep_heartbeat

logger = get_logger(__name__)

IDEMPOTENCY_MARKER_TTL_SECONDS = 3600

# The claim is short-lived and renewed every CLAIM_RENEW_INTERVAL_SECONDS while
# its run is alive, so a task of any length keeps it and a crashed worker's claim
# lapses within one TTL. It stays well below the stream's reclaim timeout: a
# message reclaimed from a crashed worker must find the claim gone, or it is
# skipped, acked and lost.
RUNNING_CLAIM_TTL_SECONDS = 60
CLAIM_RENEW_INTERVAL_SECONDS = 20

# An unacked message comes back at every reclaim, ten minutes apart at the least, so
# this gives a deploy, or a release rolled back and shipped again, about two hours.
MAX_UNKNOWN_TASK_DELIVERIES = 12
UNKNOWN_TASK_COUNTER_TTL_SECONDS = 86400

RELEASE_CLAIM_SCRIPT = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""

# A claim that is gone is taken again: it lapses in a Redis outage longer than its
# TTL, and one the run never got, because Redis was away at its start, is not there.
RENEW_CLAIM_SCRIPT = """
local owner = redis.call('GET', KEYS[1])
if not owner or owner == ARGV[1] then
    redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
    return 1
end
return 0
"""


def build_idempotency_marker_key(task_id: str) -> str:
    return f"taskiq:done:{task_id}"


def build_running_claim_key(task_id: str) -> str:
    return f"taskiq:running:{task_id}"


def build_unknown_task_key(task_id: str) -> str:
    return f"taskiq:unknown:{task_id}"


class IdempotencyReceiver(Receiver):
    """Skip a delivery whose task already completed or is running right now.

    The completion marker is written after a successful run but before the
    result is saved and the message acked, so a worker crash between the side
    effect and XACK no longer causes a duplicate execution on reclaim. The
    running claim covers the other duplicate: two deliveries of one task id in
    flight at once, as when the outbox sweeper republishes a row whose
    after-commit publish already went out. The claim is renewed while the run
    lasts, and a failed run releases it so a retry can take it. Dedup is best-effort: on any Redis error the receiver
    fails open and executes - the baseline semantics stay at-least-once.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._marker_client = get_marker_redis_singleton()
        self._reported_unknown_tasks: set[str] = set()
        self._running_here: set[str] = set()

    async def prefetcher(
        self, queue: asyncio.Queue[Any], finish_event: asyncio.Event
    ) -> None:
        # Runs from the end of the startup until this process stops taking
        # messages, which is as long as it may call itself alive.
        heartbeat = asyncio.create_task(keep_heartbeat())
        try:
            await super().prefetcher(queue, finish_event)
        finally:
            heartbeat.cancel()

    async def callback(
        self, message: bytes | AckableMessage, raise_err: bool = False
    ) -> None:
        task = self._parse(message)
        if task is None:
            await super().callback(message, raise_err)
            return
        # Every line logged from here on, taskiq's own included, carries the task id.
        token = request_id_var.set(task.task_id)
        try:
            if self.broker.find_task(task.task_name) is None:
                ack = message.ack if isinstance(message, AckableMessage) else None
                await self._postpone_unknown_task(task, AckController(ack))
            else:
                await super().callback(message, raise_err)
        finally:
            request_id_var.reset(token)

    def _parse(self, message: bytes | AckableMessage) -> TaskiqMessage | None:
        """None for a message taskiq cannot parse either: it logs and acks that one."""
        data = message.data if isinstance(message, AckableMessage) else message
        try:
            return self.broker.formatter.loads(message=data)
        except Exception:
            return None

    async def _postpone_unknown_task(
        self, task: TaskiqMessage, ack_controller: AckController
    ) -> None:
        """
        Leave the message of a task this worker does not know in the stream, where
        the next reclaim hands it to any worker: during a deploy the old one
        receives tasks only the new release has. Acked and reported once the
        deliveries run out.
        """
        key = build_unknown_task_key(task.task_id)
        try:
            async with self._marker_client.pipeline(transaction=True) as transaction:
                transaction.incr(key)
                transaction.expire(key, UNKNOWN_TASK_COUNTER_TTL_SECONDS)
                deliveries, _ = await transaction.execute()
        except Exception:
            logger.warning(
                "Delivery of unknown task %s with id %s not counted; left pending",
                task.task_name,
                task.task_id,
            )
            return
        if deliveries < MAX_UNKNOWN_TASK_DELIVERIES:
            logger.warning(
                "Unknown task %s with id %s left pending, delivery %d of %d",
                task.task_name,
                task.task_id,
                deliveries,
                MAX_UNKNOWN_TASK_DELIVERIES,
            )
            if task.task_name not in self._reported_unknown_tasks:
                self._reported_unknown_tasks.add(task.task_name)
                _report_unknown_task(
                    task, "Worker received a task it does not know", "warning"
                )
            return
        logger.error(
            "Unknown task %s with id %s dropped after %d deliveries",
            task.task_name,
            task.task_id,
            deliveries,
        )
        _report_unknown_task(task, "Message of an unknown task dropped", "error")
        if ack_controller.is_ackable:
            await ack_controller.ack()

    async def run_task(
        self,
        target: Callable[..., Any],
        message: TaskiqMessage,
        ack_controller: AckController | None = None,
    ) -> TaskiqResult[Any]:
        # Known without Redis: after a long outage the claim has lapsed, and the
        # stream may hand this process the message it is still running.
        if message.task_id in self._running_here:
            _withhold_ack(ack_controller)
            return _skipped()
        self._running_here.add(message.task_id)
        try:
            return await self._run_claimed(target, message, ack_controller)
        finally:
            self._running_here.discard(message.task_id)

    async def _run_claimed(
        self,
        target: Callable[..., Any],
        message: TaskiqMessage,
        ack_controller: AckController | None,
    ) -> TaskiqResult[Any]:
        # Claim first, then read the marker. Read first, a run finishing in
        # between would write its marker and release its claim, and this
        # delivery would take the free claim and run again. A run releases only
        # after its marker is written, so a claim that is free is one whose
        # marker, if any, is already readable.
        claim_token = await self._claim(message.task_id)
        if claim_token is None:
            logger.debug(
                "Task %s is running elsewhere, skipping duplicate delivery",
                message.task_id,
            )
            _withhold_ack(ack_controller)
            return _skipped()
        if await self._is_done(message.task_id):
            logger.debug(
                "Task %s already completed, skipping duplicate delivery",
                message.task_id,
            )
            await self._release_claim(message.task_id, claim_token)
            return _skipped()

        heartbeat = asyncio.create_task(self._keep_claim(message.task_id, claim_token))
        try:
            result = await super().run_task(target, message, ack_controller)
            if not result.is_err:
                await self._mark_done(message.task_id)
        finally:
            heartbeat.cancel()
            # After the marker, never before: in between, a duplicate would
            # find neither and run.
            await self._release_claim(message.task_id, claim_token)
        return result

    async def _keep_claim(self, task_id: str, token: str) -> None:
        """Renew the claim for as long as the run lasts; cancelled when it ends.

        A renewal that fails is logged and the next one tried: the claim lapses
        only if renewals keep failing for a whole TTL, and the next one that
        succeeds takes it back unless another delivery holds it by then.
        """
        while True:
            await asyncio.sleep(CLAIM_RENEW_INTERVAL_SECONDS)
            try:
                await cast(
                    Awaitable[int],
                    self._marker_client.eval(
                        RENEW_CLAIM_SCRIPT,
                        1,
                        build_running_claim_key(task_id),
                        token,
                        str(RUNNING_CLAIM_TTL_SECONDS),
                    ),
                )
            except Exception:
                logger.warning("Failed to renew running claim for task %s", task_id)

    async def _is_done(self, task_id: str) -> bool:
        try:
            marker = await self._marker_client.get(
                build_idempotency_marker_key(task_id)
            )
        except Exception:
            logger.warning(
                "Idempotency marker check failed for task %s; executing anyway",
                task_id,
            )
            return False
        return marker is not None

    async def _claim(self, task_id: str) -> str | None:
        """Answer the token this run holds the claim under, or None when another
        delivery holds it. A Redis error fails open with a token nobody stored."""
        token = str(uuid4())
        try:
            acquired = await self._marker_client.set(
                build_running_claim_key(task_id),
                token,
                ex=RUNNING_CLAIM_TTL_SECONDS,
                nx=True,
            )
        except Exception:
            logger.warning(
                "Running claim failed for task %s; executing anyway", task_id
            )
            return token
        return token if acquired else None

    async def _mark_done(self, task_id: str) -> None:
        try:
            await self._marker_client.set(
                build_idempotency_marker_key(task_id),
                "1",
                ex=IDEMPOTENCY_MARKER_TTL_SECONDS,
            )
        except Exception:
            logger.warning("Failed to set idempotency marker for task %s", task_id)

    async def _release_claim(self, task_id: str, token: str) -> None:
        # Compare and delete in one step: a run that outlived its claim must not
        # delete the claim a reclaimed delivery took after it expired.
        try:
            await cast(
                Awaitable[int],
                self._marker_client.eval(
                    RELEASE_CLAIM_SCRIPT, 1, build_running_claim_key(task_id), token
                ),
            )
        except Exception:
            # The claim still expires on its own; a retry arriving before that
            # is skipped, which is why this is logged as a warning.
            logger.warning("Failed to release running claim for task %s", task_id)


def _report_unknown_task(
    task: TaskiqMessage, text: str, level: Literal["warning", "error"]
) -> None:
    with sentry_sdk.new_scope() as scope:
        scope.set_tag("taskiq.task_name", task.task_name)
        scope.set_context("taskiq", {"task_id": task.task_id})
        sentry_sdk.capture_message(text, level=level)


def _withhold_ack(ack_controller: AckController | None) -> None:
    """Leave a delivery that found a live claim pending in the stream.

    It may be the stream reclaiming the very entry the claim holder is still
    running; acked here, the entry would be gone if that worker then crashed.
    Left pending, it is reclaimed again later and then finds either the done
    marker or a lapsed claim. The holder's own ack settles the entry, since
    XACK is per group, not per consumer. Marking the controller acked is the
    only way to stop `Receiver.callback` from acking it after this returns.
    """
    if ack_controller is not None:
        ack_controller.is_acked = True


def _skipped() -> TaskiqResult[Any]:
    return TaskiqResult(is_err=False, return_value=None, execution_time=0.0)
