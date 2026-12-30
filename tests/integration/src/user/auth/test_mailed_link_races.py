"""A mailed link spent while the account behind it is blocked or deleted.

The other session holds its change uncommitted until PostgreSQL reports the
link's flow waiting on the row; the flow's own session has loaded the old row.
"""

import asyncio
from collections.abc import AsyncGenerator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from sqlalchemy.sql.dml import UpdateBase

from src.core.auth.errors import RefreshTokenReuseError
from src.core.cache.memory_cache import InMemoryCache
from src.core.database.uow import ApplicationUnitOfWork
from src.core.utils.security import verify_password
from src.event_log.models import EventLog
from src.user.auth import refresh_reuse
from src.user.auth.realm import USER_AUTH_REALM
from src.user.auth.schemas import ResetPasswordModel, VerifyEmailRequestModel
from src.user.auth.usecases import reset_password_confirm, verify_email
from src.user.models import User
from tests.factories.token_factory import (
    build_reset_password_token,
    build_verification_token,
)
from tests.factories.user_factory import build_user
from tests.fakes.redis import InMemoryRedis
from tests.helpers.races import WAIT_SECONDS, pause, wait_for_lock_wait

pytestmark = pytest.mark.asyncio(loop_scope="session")

PASSWORD = "StrongPass1!"


class Link:
    def __init__(
        self, engine: AsyncEngine, user_id: UUID, email: str, cache: InMemoryCache
    ) -> None:
        self.engine = engine
        self.user_id = user_id
        self.email = email
        self.cache = cache
        self.redis = InMemoryRedis()
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def _spend(
        self, session: AsyncSession, flow: str, token: str, password: str = PASSWORD
    ) -> Any:
        uow = ApplicationUnitOfWork(session)
        if flow == "verify":
            return await verify_email.VerifyEmailUseCase(
                uow, self.redis, self.cache
            ).execute(VerifyEmailRequestModel(token=token, password=password))
        return await reset_password_confirm.ResetPasswordConfirmUseCase(
            uow, self.redis, self.cache
        ).execute(ResetPasswordModel(token=token, password=password))

    async def token(self, flow: str) -> str:
        build = (
            build_verification_token if flow == "verify" else build_reset_password_token
        )
        return await build({"email": self.email}, self.redis)

    async def verify(self, token: str) -> Any:
        async with self.sessions() as session:
            return await self._spend(session, "verify", token)

    async def reset(self, token: str, password: str) -> Any:
        async with self.sessions() as session:
            return await self._spend(session, "reset", token, password)

    async def stored_hash(self) -> str:
        async with self.sessions() as session:
            return (await session.get_one(User, self.user_id)).password_hash

    async def spend_against(self, flow: str, change: UpdateBase) -> Any:
        token = await self.token(flow)
        async with self.sessions() as holder, self.sessions() as session:
            # Held: the identity map is weak, and a collected row is not stale.
            stale = await session.get(User, self.user_id)
            assert stale is not None
            await session.commit()
            await holder.execute(change)
            spending = asyncio.ensure_future(self._spend(session, flow, token))
            try:
                await wait_for_lock_wait(self.engine, "users")
            finally:
                await holder.commit()
                await asyncio.wait([spending], timeout=WAIT_SECONDS)
            return await asyncio.wait_for(spending, WAIT_SECONDS)

    async def events(self) -> list[EventLog]:
        async with self.sessions() as session:
            rows = await session.scalars(
                select(EventLog).where(EventLog.object_id == self.user_id)
            )
            return list(rows)


@pytest_asyncio.fixture(loop_scope="session")
async def link(
    integration_engine: AsyncEngine, cache: InMemoryCache
) -> AsyncGenerator[Link]:
    user = build_user(
        email=f"{uuid4().hex}@example.com",
        username=uuid4().hex,
        password=PASSWORD,
        is_verified=False,
    )
    async with AsyncSession(integration_engine, expire_on_commit=False) as session:
        session.add(user)
        await session.commit()
    yield Link(integration_engine, user.id, user.email, cache)
    async with AsyncSession(integration_engine) as session:
        await session.execute(delete(EventLog).where(EventLog.object_id == user.id))
        await session.execute(delete(User).where(User.id == user.id))
        await session.commit()


@pytest.mark.parametrize("flow", ["verify", "reset"])
@pytest.mark.parametrize("change", ["block", "delete"])
async def test_a_link_is_refused_once_its_account_is_blocked_or_gone(
    link: Link, flow: str, change: str
) -> None:
    """A check on the row read before the wait would verify, or hand a new
    password to, an account an admin has just shut."""
    statement: UpdateBase = delete(User).where(User.id == link.user_id)
    if change == "block":
        statement = update(User).where(User.id == link.user_id).values(is_active=False)
    failures = USER_AUTH_REALM.keys.login_failures(link.email)
    sessions = USER_AUTH_REALM.keys.sessions(str(link.user_id))
    await link.redis.set(failures, "5", ex=600)
    await link.redis.zadd(sessions, {"session": 1})

    result = await link.spend_against(flow, statement)

    assert result.success is False
    assert await link.events() == []
    assert await link.redis.get(failures) == "5"
    assert await link.redis.zrange(sessions, 0, -1) == ["session"]


async def test_two_parallel_verifications_verify_once(
    link: Link, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both read a live link and a right password; the one that waited for the
    row finds the account verified."""
    token = await link.token("verify")
    paused = pause(monkeypatch, verify_email, "password_still_matches", after=True)
    first = asyncio.create_task(link.verify(token))
    await asyncio.wait_for(paused.reached.wait(), WAIT_SECONDS)
    second = asyncio.create_task(link.verify(token))
    await wait_for_lock_wait(link.engine, "users")
    paused.release.set()

    assert (await first).success
    assert (await second).success
    assert [event.event_type for event in await link.events()] == [
        "user.email_verified"
    ]
    assert not (await link.verify(token)).success


async def test_two_parallel_resets_set_one_password(
    link: Link, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both read a live link; the one that waited for the row finds it spent."""
    token = await link.token("reset")
    paused = pause(monkeypatch, link.cache, "invalidate", after=False)
    first = asyncio.create_task(link.reset(token, "FirstPass1!"))
    await asyncio.wait_for(paused.reached.wait(), WAIT_SECONDS)
    second = asyncio.create_task(link.reset(token, "SecondPass1!"))
    await wait_for_lock_wait(link.engine, "users")
    paused.release.set()

    assert (await first).success
    assert not (await second).success
    assert await verify_password("FirstPass1!", await link.stored_hash())
    codes = [event.event_type for event in await link.events()]
    assert sorted(codes) == ["user.email_verified", "user.password_reset"]


async def test_no_transaction_is_open_while_a_verification_hashes(
    link: Link, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only a real session shows a lookup that left its transaction open."""
    token = await link.token("verify")
    paused = pause(monkeypatch, verify_email, "verify_password", after=False)
    idle_before = link.engine.pool.checkedout()  # type: ignore[attr-defined]
    task = asyncio.create_task(link.verify(token))
    await asyncio.wait_for(paused.reached.wait(), WAIT_SECONDS)
    held = link.engine.pool.checkedout() - idle_before  # type: ignore[attr-defined]
    paused.release.set()

    assert (await task).success
    assert held == 0


async def test_a_recorded_reuse_is_committed_on_a_session_of_its_own(
    link: Link, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request that detected it answers 401 and commits nothing itself."""
    monkeypatch.setattr(refresh_reuse, "async_session", link.sessions)

    await refresh_reuse.record_refresh_reuse(
        RefreshTokenReuseError(
            "reuse", subject_id=str(link.user_id), session_id="session"
        ),
        "203.0.113.7",
    )

    [event] = await link.events()
    assert event.event_type == "user.refresh_reuse_detected"
    assert event.payload == {"session_id": "session"}
    assert event.actor_id is None and str(event.ip_address) == "203.0.113.7"
