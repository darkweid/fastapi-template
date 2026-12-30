import json
from pathlib import Path
import shlex
from typing import Any
from unittest.mock import AsyncMock

import pytest
from taskiq import InMemoryBroker, ScheduledTask, TaskiqMessage
from taskiq.middlewares import SmartRetryMiddleware
from taskiq_redis import RedisStreamBroker
import yaml

from src.core.email_service.tasks import (
    send_email_task,
    send_email_with_s3_attachments_task,
)
from src.core.utils.datetime_utils import get_utc_now
from src.user.auth.tasks import (
    send_reset_password_email_task,
    send_verification_email_task,
)
from taskiq_worker.broker import (
    RetryScheduleSource,
    broker,
    create_production_broker,
    create_retry_schedule_source,
)
from taskiq_worker.middlewares import SentryMiddleware

PROJECT_ROOT = Path(__file__).resolve().parents[3]


def test_testing_env_selects_inmemory_broker() -> None:
    # The suite runs with TESTING=true, so the module-level broker must be the
    # inline in-memory one.
    assert isinstance(broker, InMemoryBroker)


def test_production_broker_assembly() -> None:
    production = create_production_broker()

    assert isinstance(production, RedisStreamBroker)
    # No result backend attached: the broker keeps taskiq's do-nothing default.
    assert type(production.result_backend).__name__ == "DummyResultBackend"
    retry_middleware = next(
        m for m in production.middlewares if isinstance(m, SmartRetryMiddleware)
    )
    assert isinstance(retry_middleware.schedule_source, RetryScheduleSource)
    assert any(isinstance(m, SentryMiddleware) for m in production.middlewares)


def test_a_new_consumer_group_starts_at_the_first_message() -> None:
    """taskiq_redis starts one at the newest: every message sent before the first
    worker started, or after Redis lost its data, was skipped without a trace."""
    production = create_production_broker()

    assert isinstance(production, RedisStreamBroker)
    assert production.consumer_id == "0"


def test_a_process_reads_no_more_messages_than_it_runs_at_once() -> None:
    """The rest of a larger read waits in this process, out of reach of an idle
    one, and for ten minutes if this one dies."""
    compose = yaml.safe_load(
        (PROJECT_ROOT / "infra/docker-compose.yml").read_text(encoding="utf-8")
    )
    argv = shlex.split(compose["services"]["worker"]["command"].replace("'", " "))
    production = create_production_broker()

    assert isinstance(production, RedisStreamBroker)
    assert production.count == int(argv[argv.index("--max-async-tasks") + 1])


async def test_a_retry_is_stored_as_json() -> None:
    """The default is pickle: whoever can write to Redis runs code in the scheduler."""
    source = create_retry_schedule_source()
    schedule = ScheduledTask(
        task_name="probe",
        labels={"_retries": 1},
        args=["a"],
        kwargs={"b": None},
        time=get_utc_now(),
    )

    stored = source._serializer.dumpb(schedule.model_dump(mode="json"))  # noqa: SLF001

    assert json.loads(stored)["task_name"] == "probe"
    assert ScheduledTask.model_validate(json.loads(stored)) == schedule


async def test_retry_schedule_source_shutdown_disconnects_its_pool() -> None:
    """taskiq_redis leaves the pool open, so every retry connection the worker or
    the scheduler opened would outlive the process's own shutdown."""
    source = create_retry_schedule_source()
    disconnect = AsyncMock()
    source._connection_pool.disconnect = disconnect  # type: ignore[method-assign]  # noqa: SLF001

    await source.shutdown()

    disconnect.assert_awaited_once()


def _retry_delays(labels: dict[str, Any], attempts: int) -> list[float]:
    """Seconds before each retry, as the production broker schedules them."""
    middleware = next(
        m
        for m in create_production_broker().middlewares
        if isinstance(m, SmartRetryMiddleware)
    )
    message = TaskiqMessage(
        task_id="id", task_name="task", labels=labels, args=[], kwargs={}
    )
    return [
        middleware.make_delay(message, retries=number) for number in range(1, attempts)
    ]


@pytest.mark.parametrize(
    "task",
    [
        send_email_task,
        send_email_with_s3_attachments_task,
        send_verification_email_task,
        send_reset_password_email_task,
    ],
    ids=lambda task: task.task_name,
)
@pytest.mark.parametrize("label_type", [None, str], ids=["declared", "as-text"])
def test_a_mail_is_retried_for_an_hour_and_a_half(
    task: Any, label_type: type[str] | None
) -> None:
    """Three attempts a minute apart lost every mail of a longer SMTP outage. A
    scheduled retry comes back with its labels as text."""
    labels = {
        name: label_type(value) if label_type else value
        for name, value in task.labels.items()
    }

    delays = _retry_delays(labels, attempts=int(labels["max_retries"]))

    assert delays == [60, 120, 240, 480, 960, 1800, 1800]


def test_a_task_without_the_label_keeps_the_even_delay() -> None:
    delays = _retry_delays({"retry_on_error": True}, attempts=3)

    assert delays == [pytest.approx(60.5, abs=0.5)] * 2
