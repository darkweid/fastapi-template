from datetime import timedelta
import logging
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from redis import exceptions as redis_exceptions
from taskiq import InMemoryBroker

from src.core.outbox import tasks as outbox_tasks
from src.core.outbox.enums import OutboxMessageStatus
from src.core.outbox.tasks import (
    MAX_PUBLISH_ATTEMPTS,
    PURGE_BATCH_SIZE,
    SWEEPER_BATCH_SIZE,
    outbox_purge,
    outbox_sweeper,
)
from src.core.utils.datetime_utils import get_utc_now
from tests.fakes.db import FakeAsyncSession, FakeUnitOfWork


def make_message(task_name: str = "outbox_probe", attempts: int = 0) -> MagicMock:
    message = MagicMock()
    message.id = uuid4()
    message.task_name = task_name
    message.args = ["hello"]
    message.kwargs = {"flag": True}
    message.attempts = attempts
    message.created_at = get_utc_now()
    return message


def make_uow(messages: list) -> tuple[FakeUnitOfWork, AsyncMock]:
    outbox_repo = AsyncMock()
    outbox_repo.get_batch_for_publish = AsyncMock(return_value=messages)
    uow = FakeUnitOfWork(repositories={"outbox": outbox_repo})
    return uow, outbox_repo


def patch_uow(uow: FakeUnitOfWork):
    return patch.object(outbox_tasks, "ApplicationUnitOfWork", return_value=uow)


async def test_sweeper_publishes_pending_with_row_id_as_task_id() -> None:
    message = make_message()
    uow, repo = make_uow([message])
    kicker = MagicMock()
    kicker.with_task_id.return_value.kiq = AsyncMock()
    task = MagicMock()
    task.kicker.return_value = kicker

    with patch_uow(uow), patch.object(
        outbox_tasks.broker, "find_task", return_value=task
    ):
        result = await outbox_sweeper(session=FakeAsyncSession())

    kicker.with_task_id.assert_called_once_with(str(message.id))
    kicker.with_task_id.return_value.kiq.assert_awaited_once_with("hello", flag=True)
    repo.mark_published.assert_awaited_once()
    assert result == "Published 1, failed 0."
    # A row younger than the grace may still be in its own after-commit publish.
    assert repo.get_batch_for_publish.await_args.kwargs["min_age"] == (
        outbox_tasks.SWEEPER_GRACE
    )


async def test_sweeper_increments_attempts_on_publish_error() -> None:
    message = make_message(attempts=0)
    uow, repo = make_uow([message])
    kicker = MagicMock()
    kicker.with_task_id.return_value.kiq = AsyncMock(side_effect=RuntimeError("down"))
    task = MagicMock()
    task.kicker.return_value = kicker

    with patch_uow(uow), patch.object(
        outbox_tasks.broker, "find_task", return_value=task
    ):
        await outbox_sweeper(session=FakeAsyncSession())

    repo.mark_publish_failure.assert_awaited_once()
    assert repo.mark_publish_failure.await_args.kwargs["final"] is False
    # Stored in the row, so the class alone: a broker's text can quote the message.
    assert repo.mark_publish_failure.await_args.args[2] == "RuntimeError"
    repo.mark_published.assert_not_awaited()


async def test_sweeper_marks_failed_after_max_attempts() -> None:
    message = make_message(attempts=MAX_PUBLISH_ATTEMPTS - 1)
    uow, repo = make_uow([message])
    kicker = MagicMock()
    kicker.with_task_id.return_value.kiq = AsyncMock(side_effect=RuntimeError("down"))
    task = MagicMock()
    task.kicker.return_value = kicker

    with patch_uow(uow), patch.object(
        outbox_tasks.broker, "find_task", return_value=task
    ), patch.object(outbox_tasks, "_report_failed_message") as report:
        await outbox_sweeper(session=FakeAsyncSession())

    assert repo.mark_publish_failure.await_args.kwargs["final"] is True
    report.assert_called_once()


@pytest.mark.parametrize(
    ("attempts", "final"), [(0, False), (MAX_PUBLISH_ATTEMPTS - 1, True)]
)
async def test_an_unregistered_task_fails_only_after_its_attempts(
    attempts: int, final: bool
) -> None:
    """During a deploy the old worker sweeps rows of a task only the new release
    knows; failed at once, they would never be delivered."""
    message = make_message(task_name="task_of_the_next_release", attempts=attempts)
    uow, repo = make_uow([message])

    with patch_uow(uow), patch.object(
        outbox_tasks.broker, "find_task", return_value=None
    ), patch.object(outbox_tasks, "_report_failed_message") as report:
        result = await outbox_sweeper(session=FakeAsyncSession())

    assert repo.mark_publish_failure.await_args.kwargs == {"final": final}
    assert report.called is final
    assert result == "Published 0, failed 1."


async def test_a_failed_message_is_logged_with_its_id_and_task_name(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outbox_tasks.logger, "propagate", True)
    message = make_message(attempts=MAX_PUBLISH_ATTEMPTS - 1)
    uow, _ = make_uow([message])

    with patch_uow(uow), patch.object(
        outbox_tasks.broker, "find_task", return_value=None
    ), caplog.at_level(logging.ERROR):
        await outbox_sweeper(session=FakeAsyncSession())

    assert str(message.id) in caplog.text
    assert message.task_name in caplog.text
    assert "hello" not in caplog.text


async def test_the_sweeper_drains_the_backlog_one_transaction_per_batch() -> None:
    """One batch a minute delivers a backlog of an hour's outage for hours. Each
    batch starts after the last row of the one before, or a row that failed would
    be tried again in the same run until its attempts are gone."""
    full = [make_message() for _ in range(SWEEPER_BATCH_SIZE)]
    batches = [full, [make_message()]]
    repo = AsyncMock()
    repo.get_batch_for_publish = AsyncMock(side_effect=batches)
    uows = [FakeUnitOfWork(repositories={"outbox": repo}) for _ in batches]

    with patch.object(
        outbox_tasks, "ApplicationUnitOfWork", side_effect=uows
    ), patch.object(outbox_tasks.broker, "find_task", return_value=None):
        result = await outbox_sweeper(session=FakeAsyncSession())

    assert [uow.commit.await_count for uow in uows] == [1, 1]
    assert [
        awaited.kwargs["after"]
        for awaited in repo.get_batch_for_publish.await_args_list
    ] == [None, (full[-1].created_at, full[-1].id)]
    assert result == f"Published 0, failed {SWEEPER_BATCH_SIZE + 1}."


def purge_uows(*deleted: int) -> tuple[list[FakeUnitOfWork], AsyncMock]:
    """One unit of work per batch; each batch answers the next count."""
    repo = AsyncMock()
    repo.purge = AsyncMock(side_effect=deleted)
    return [FakeUnitOfWork(repositories={"outbox": repo}) for _ in deleted], repo


async def test_purge_keeps_each_status_for_its_own_retention() -> None:
    uows, repo = purge_uows(5, 2)
    frozen_now = get_utc_now()

    with patch.object(
        outbox_tasks, "ApplicationUnitOfWork", side_effect=uows
    ), patch.object(outbox_tasks, "get_utc_now", return_value=frozen_now):
        result = await outbox_purge(session=FakeAsyncSession())

    assert [awaited.args[1:] for awaited in repo.purge.await_args_list] == [
        (OutboxMessageStatus.PUBLISHED, frozen_now - timedelta(days=7)),
        (OutboxMessageStatus.FAILED, frozen_now - timedelta(days=30)),
    ]
    assert result == "Deleted 5 published, 2 failed outbox messages."


async def test_purge_commits_each_batch_and_stops_at_a_short_one() -> None:
    """One transaction over the whole backlog would hold its row locks for as long
    as the backlog is big, and lose all of it to one failure."""
    full = PURGE_BATCH_SIZE
    uows, repo = purge_uows(full, full, 1, full, 0)

    with patch.object(outbox_tasks, "ApplicationUnitOfWork", side_effect=uows):
        result = await outbox_purge(session=FakeAsyncSession())

    assert repo.purge.await_count == 5
    assert all(
        awaited.kwargs == {"limit": full} for awaited in repo.purge.await_args_list
    )
    assert [uow.commit.await_count for uow in uows] == [1] * 5
    assert result == f"Deleted {2 * full + 1} published, {full} failed outbox messages."


class RefusingBroker(InMemoryBroker):
    """Fails where a real broker does, below `kiq`, which wraps the error."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        self.kicks = 0
        self.register_task(AsyncMock(), task_name="outbox_probe")

    async def kick(self, message: object) -> None:
        self.kicks += 1
        raise self.error


@pytest.mark.parametrize(
    "error",
    [
        redis_exceptions.ConnectionError("connection refused"),
        redis_exceptions.TimeoutError("timed out"),
        redis_exceptions.OutOfMemoryError("command not allowed"),
        redis_exceptions.ReadOnlyError("read only replica"),
        redis_exceptions.ResponseError("MISCONF cannot persist"),
        redis_exceptions.ResponseError("NOREPLICAS not enough replicas"),
        ConnectionResetError("reset by peer"),
    ],
    ids=lambda error: f"{type(error).__name__}-{str(error).split()[0]}",
)
async def test_an_unavailable_broker_ends_the_run_and_spends_no_attempt(
    error: Exception, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Redis outage says nothing about the message; counting it moved every
    pending row to FAILED within ten sweeps of a flapping Redis."""
    first = make_message(attempts=MAX_PUBLISH_ATTEMPTS - 1)
    full = [first, *(make_message() for _ in range(SWEEPER_BATCH_SIZE - 1))]
    uow, repo = make_uow(full)
    broker = RefusingBroker(error)
    monkeypatch.setattr(outbox_tasks, "broker", broker)

    with patch_uow(uow), patch.object(outbox_tasks, "_report_failed_message") as report:
        result = await outbox_sweeper(session=FakeAsyncSession())

    repo.mark_publish_failure.assert_awaited_once()
    assert repo.mark_publish_failure.await_args.args[1] == first.id
    assert type(error).__name__ in repo.mark_publish_failure.await_args.args[2]
    assert repo.mark_publish_failure.await_args.kwargs == {
        "final": False,
        "count_attempt": False,
    }
    report.assert_not_called()
    assert broker.kicks == 1
    assert result == "Published 0, failed 1."


async def test_a_message_the_broker_refuses_spends_an_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uow, repo = make_uow([make_message(), make_message()])
    broker = RefusingBroker(redis_exceptions.ResponseError("WRONGTYPE"))
    monkeypatch.setattr(outbox_tasks, "broker", broker)

    with patch_uow(uow):
        await outbox_sweeper(session=FakeAsyncSession())

    assert repo.mark_publish_failure.await_args_list[0].kwargs == {"final": False}
    assert broker.kicks == 2
