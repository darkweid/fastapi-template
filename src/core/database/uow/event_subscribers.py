"""Subscribers to the domain events a unit of work publishes, listed in
`src/main/event_subscribers.py`.

A subscriber runs on the publisher's session inside its transaction, so its writes
commit with the action and its failure fails the action.
"""

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.core.database.uow.application import ApplicationUnitOfWork
    from src.event_log.events import PublishedEvent

EventSubscriber = Callable[["ApplicationUnitOfWork", "PublishedEvent"], Awaitable[None]]

_subscribers: list[EventSubscriber] = []


def subscribe_to_events(subscriber: EventSubscriber) -> None:
    if subscriber not in _subscribers:
        _subscribers.append(subscriber)


def event_subscribers() -> tuple[EventSubscriber, ...]:
    return tuple(_subscribers)
