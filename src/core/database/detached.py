from collections.abc import AsyncIterator, Iterable, Iterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import instance_state
from sqlalchemy.orm.collections import collection_adapter


class DetachedRead:
    def __init__(self) -> None:
        self.instances: list[object] = []

    def detach(self, *instances: object | None) -> None:
        """Mark instances, with everything eager-loaded under them, to leave the session
        when the block ends."""
        self.instances.extend(
            instance for instance in instances if instance is not None
        )


def _loaded_graph(roots: Iterable[object]) -> Iterator[object]:
    """Every instance reachable through relationships already loaded; nothing lazy-loads
    here."""
    seen: set[int] = set()
    stack = list(roots)
    while stack:
        instance = stack.pop()
        if id(instance) in seen:
            continue
        seen.add(id(instance))
        yield instance
        state = instance_state(instance)
        for relationship in state.mapper.relationships:
            value = state.dict.get(relationship.key)
            if value is None:
                continue
            if relationship.uselist:
                # Iterating a dict-shaped collection (`attribute_keyed_dict`)
                # yields its keys, not its members.
                stack.extend(collection_adapter(value) or ())
            else:
                stack.append(value)


@asynccontextmanager
async def detached_read(session: AsyncSession) -> AsyncIterator[DetachedRead]:
    """A read that leaves neither a transaction nor tracked instances behind.

    A read outside a unit of work autobegins a transaction that would hold a pooled
    connection until the response. The block rolls it back when it opened it, on an
    error too.

    The rollback expires every instance in the session, so what the block detaches
    leaves first, one by one: `expunge` does not cascade along a relationship
    without that cascade. The instances stay readable; a write re-reads the row in
    its unit of work.
    """
    owns_transaction = not session.in_transaction()
    read = DetachedRead()
    try:
        yield read
    finally:
        try:
            for instance in _loaded_graph(read.instances):
                if instance_state(instance).persistent:
                    session.expunge(instance)
        finally:
            if owns_transaction:
                await session.rollback()
