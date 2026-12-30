"""Promoting an address a stranger registered first, on the real row and lock."""

import asyncio
from collections.abc import AsyncGenerator
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from scripts.app import create_admin
from src.core.cache.memory_cache import InMemoryCache
from src.core.database.uow import ApplicationUnitOfWork
from src.core.utils.security import verify_password
from src.event_log.models import EventLog
from src.user.auth.realm import (
    RESET_PASSWORD_PURPOSE,
    USER_AUTH_REALM,
    VERIFICATION_PURPOSE,
)
from src.user.auth.schemas import LoginUserModel
from src.user.auth.usecases import login
from src.user.enums import UserRole
from src.user.models import User
from tests.factories.user_factory import build_user
from tests.fakes.redis import InMemoryRedis
from tests.helpers.races import WAIT_SECONDS, pause, wait_for_lock_wait

pytestmark = pytest.mark.asyncio(loop_scope="session")

STRANGERS = "StrangersPass1!"
OPERATORS = "OperatorsPass1!"

Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
def sessions(integration_engine: AsyncEngine) -> Sessions:
    return async_sessionmaker(integration_engine, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def stranger(sessions: Sessions) -> AsyncGenerator[User]:
    marker = uuid4().hex
    user = build_user(
        email=f"{marker}@example.com", username=marker, password=STRANGERS
    )
    async with sessions() as session:
        session.add(user)
        await session.commit()
    yield user
    async with sessions() as session:
        await session.execute(delete(EventLog).where(EventLog.object_id == user.id))
        await session.execute(delete(User).where(User.id == user.id))
        await session.commit()


async def _promote(
    sessions: Sessions,
    email: str,
    redis: InMemoryRedis,
    cache: InMemoryCache,
    password: str = OPERATORS,
) -> None:
    async with sessions() as session:
        await create_admin.ensure_admin(
            ApplicationUnitOfWork(session),
            redis,
            cache,
            email=email,
            password=password,
            first_name="Admin",
            last_name="User",
            username="admin",
            phone_number="+10000000000",
        )


async def test_the_stranger_loses_every_way_in(
    sessions: Sessions, stranger: User, cache: InMemoryCache
) -> None:
    """A sign-in holding the row has its session in Redis only later: the
    promotion waits for it, or its wipe misses that session."""
    redis = InMemoryRedis()
    links = [
        USER_AUTH_REALM.keys.one_time(purpose, stranger.email)
        for purpose in (VERIFICATION_PURPOSE, RESET_PASSWORD_PURPOSE)
    ]
    for link in links:
        await redis.set(link, "jti", ex=600)

    with pytest.MonkeyPatch.context() as monkeypatch:
        paused = pause(monkeypatch, login, "issue_session_pair", after=False)
        async with sessions() as session:
            sign_in = asyncio.create_task(
                login.LoginUserUseCase(
                    ApplicationUnitOfWork(session), redis, cache
                ).execute(LoginUserModel(email=stranger.email, password=STRANGERS))
            )
            await asyncio.wait_for(paused.reached.wait(), WAIT_SECONDS)
            promotion = asyncio.create_task(
                _promote(sessions, stranger.email, redis, cache)
            )
            await wait_for_lock_wait(sessions.kw["bind"], "users")
            paused.release.set()
            assert (await sign_in).access_token
            await promotion

    index = USER_AUTH_REALM.keys.sessions(str(stranger.id))
    assert await redis.zrange(index, 0, -1) == []
    assert await redis.exists(*links) == 0
    async with sessions() as session:
        account = await session.get_one(User, stranger.id)
        events = await session.scalars(
            select(EventLog).where(
                EventLog.object_id == stranger.id, EventLog.actor_type == "system"
            )
        )
        recorded = {event.event_type: event.payload for event in events}
    assert account.role == UserRole.ADMIN
    assert await verify_password(OPERATORS, account.password_hash)
    assert recorded["user.role_granted"] == {"role": UserRole.ADMIN.value}
    assert "user.password_reset" in recorded


async def test_a_second_run_waits_and_leaves_the_new_admin_alone(
    sessions: Sessions,
    stranger: User,
    cache: InMemoryCache,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    redis = InMemoryRedis()
    paused = pause(monkeypatch, create_admin, "invalidate_all_sessions", after=False)
    first = asyncio.create_task(_promote(sessions, stranger.email, redis, cache))
    await asyncio.wait_for(paused.reached.wait(), WAIT_SECONDS)
    second = asyncio.create_task(
        _promote(sessions, stranger.email, redis, cache, password="SecondPass1!")
    )
    await wait_for_lock_wait(sessions.kw["bind"], "users")
    paused.release.set()
    await asyncio.gather(first, second)

    async with sessions() as session:
        account = await session.get_one(User, stranger.id)
    assert await verify_password(OPERATORS, account.password_hash)


async def test_a_taken_username_ends_in_a_message_without_the_row(
    sessions: Sessions,
    stranger: User,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The driver's text quotes the row, password hash included."""
    email = f"{uuid4().hex}@example.com"
    monkeypatch.setattr(create_admin, "tasks_async_session", sessions)
    monkeypatch.setattr(create_admin, "create_redis_client", lambda _: InMemoryRedis())
    monkeypatch.setenv("ADMIN_EMAIL", email)
    monkeypatch.setenv("ADMIN_PASSWORD", OPERATORS)
    monkeypatch.setenv("ADMIN_USERNAME", stranger.username.upper())

    with pytest.raises(SystemExit) as stopped:
        await create_admin.main()

    assert stopped.value.code == 1
    output = capsys.readouterr()
    assert "ADMIN_USERNAME" in output.err
    printed = (output.out + output.err).lower()
    assert "traceback" not in printed
    assert stranger.username not in printed
    assert email not in printed
    async with sessions() as session:
        assert await session.scalar(select(User).where(User.email == email)) is None
