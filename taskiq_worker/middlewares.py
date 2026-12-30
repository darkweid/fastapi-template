from typing import Any

import sentry_sdk
from taskiq import TaskiqMessage, TaskiqMiddleware, TaskiqResult
from taskiq.middlewares import SmartRetryMiddleware

from src.core.errors.describe import reportable
from src.core.errors.scrubbed import NotRetryableError


class RetryMiddleware(SmartRetryMiddleware):
    """Doubles the delay before each retry of a task labelled `max_retry_delay`, up to
    that many seconds. A NotRetryableError ends the task at once."""

    def make_delay(self, message: TaskiqMessage, retries: int) -> float:
        max_delay = message.labels.get("max_retry_delay")
        if max_delay is None:
            return super().make_delay(message, retries)
        return min(self.default_delay * 2.0 ** (retries - 1), float(max_delay))

    async def on_error(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
        exception: BaseException,
    ) -> None:
        if not isinstance(exception, NotRetryableError):
            await super().on_error(message, result, exception)


class SentryMiddleware(TaskiqMiddleware):
    """The single reporting point for an exception that escapes a task: one event per
    failed attempt."""

    def on_error(
        self,
        message: TaskiqMessage,
        result: TaskiqResult[Any],
        exception: BaseException,
    ) -> None:
        with sentry_sdk.new_scope() as scope:
            scope.set_tag("taskiq.task_name", message.task_name)
            scope.set_context("taskiq", {"task_id": message.task_id})
            sentry_sdk.capture_exception(reportable(exception))
