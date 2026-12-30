from functools import partial
import json
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from taskiq.decor import AsyncTaskiqDecoratedTask
import uuid6

from src.core.database.uow import ApplicationUnitOfWork
from src.core.outbox.repositories import OutboxRepository


def _survives_json_round_trip(original: Any, decoded: Any) -> bool:
    """Type-strict deep equality between a value and its JSON round-trip.

    Plain `==` is not enough: a `StrEnum` equals its string, yet the inline publish
    would send the enum and a sweeper republish the string.
    """
    if type(original) is not type(decoded):
        return False
    if type(original) is dict:
        if len(original) != len(decoded):
            return False
        return all(
            type(original_key) is type(decoded_key)
            and original_key == decoded_key
            and _survives_json_round_trip(original_value, decoded_value)
            for (original_key, original_value), (decoded_key, decoded_value) in zip(
                original.items(), decoded.items(), strict=True
            )
        )
    if type(original) is list:
        if len(original) != len(decoded):
            return False
        return all(
            _survives_json_round_trip(original_item, decoded_item)
            for original_item, decoded_item in zip(original, decoded, strict=True)
        )
    return bool(original == decoded)


class TaskDispatcher:
    """Single entry point for enqueueing background tasks.

    `enqueue` fires immediately; `enqueue_transactional` stores the task as an
    outbox row inside the caller's transaction and publishes it after commit. The
    sweeper delivers it if that publish fails.
    """

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory
        self._outbox_repository = OutboxRepository()

    async def enqueue(
        self, task: AsyncTaskiqDecoratedTask[Any, Any], *args: Any, **kwargs: Any
    ) -> None:
        await task.kiq(*args, **kwargs)

    async def enqueue_transactional(
        self,
        uow: ApplicationUnitOfWork,
        task: AsyncTaskiqDecoratedTask[Any, Any],
        *args: Any,
        **kwargs: Any,
    ) -> None:
        # A non-JSON value would otherwise fail deep inside the INSERT. The
        # round trip also refuses values JSON coerces (int dict keys, nested
        # tuples): the inline publish and a sweeper republish would send
        # different payloads.
        payload = {"args": list(args), "kwargs": kwargs}
        try:
            encoded_payload = json.dumps(payload, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise TypeError(
                f"Arguments for task '{task.task_name}' must be JSON-serializable "
                f"(they are stored in a JSONB outbox row): {exc}"
            ) from exc
        if not _survives_json_round_trip(payload, json.loads(encoded_payload)):
            raise TypeError(
                f"Arguments for task '{task.task_name}' must survive a JSON "
                "round-trip unchanged (a sweeper republish sends the stored "
                "JSONB form): avoid enums, int dict keys and nested tuples"
            )
        # The hook needs the id before flush, and it doubles as the broker
        # task_id that the worker deduplicates by. uuid7, like the model's own
        # default.
        message_id = uuid6.uuid7()
        await uow.outbox.create(
            uow.session,
            {
                "id": message_id,
                "task_name": task.task_name,
                "args": list(args),
                "kwargs": kwargs,
            },
        )
        uow.add_after_commit_hook(
            partial(self._publish, task, message_id, args, kwargs)
        )

    async def _publish(
        self,
        task: AsyncTaskiqDecoratedTask[Any, Any],
        message_id: UUID,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> None:
        # The hook survives the rollback of a SAVEPOINT inside the unit of work,
        # the outbox row does not: never run a task for work that did not
        # commit.
        async with self._session_factory() as session:
            if not await self._outbox_repository.exists(session, id=message_id):
                return
        await task.kicker().with_task_id(str(message_id)).kiq(*args, **kwargs)
        async with self._session_factory() as session, session.begin():
            await self._outbox_repository.mark_published(session, message_id)
