"""Every subscriber to published domain events. One missing here never runs, in the API
or in the worker."""

from src.core.database.uow.event_subscribers import EventSubscriber, subscribe_to_events

EVENT_SUBSCRIBERS: tuple[EventSubscriber, ...] = ()


def register_event_subscribers() -> None:
    for subscriber in EVENT_SUBSCRIBERS:
        subscribe_to_events(subscriber)
