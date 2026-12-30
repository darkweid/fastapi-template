from collections.abc import AsyncGenerator

import pytest

from src.core.database import engine as db_engine, session as db_session
from src.core.database.session import get_session, get_unit_of_work
from src.core.database.uow import ApplicationUnitOfWork
from tests.fakes.db import FakeAsyncSession


class FakeSessionContext:
    def __init__(self, value: object) -> None:
        self._value = value

    async def __aenter__(self) -> object:
        return self._value

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object | None,
    ) -> None:
        return None


class FakeSessionMaker:
    def __init__(self, value: object) -> None:
        self._value = value

    def __call__(self) -> FakeSessionContext:
        return FakeSessionContext(self._value)


def test_web_engine_pre_pings_connections() -> None:
    assert db_engine.engine.pool._pre_ping is True


def test_tasks_engine_pre_pings_connections() -> None:
    assert db_engine.tasks_engine.pool._pre_ping is True


def test_tasks_async_session_uses_tasks_engine() -> None:
    assert db_session.tasks_async_session.kw["bind"] is db_engine.tasks_engine


@pytest.mark.asyncio
async def test_get_session_yields_session_from_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_session = object()
    fake_factory = FakeSessionMaker(fake_session)
    monkeypatch.setattr("src.core.database.session.async_session", fake_factory)

    session_generator: AsyncGenerator[object] = get_session()
    session = await session_generator.__anext__()

    assert session is fake_session
    await session_generator.aclose()


@pytest.mark.asyncio
async def test_get_unit_of_work_wraps_the_request_session() -> None:
    session = FakeAsyncSession()

    generator = get_unit_of_work(session=session)
    uow = await generator.__anext__()

    assert isinstance(uow, ApplicationUnitOfWork)
    async with uow:
        assert uow.session is session
    await generator.aclose()
