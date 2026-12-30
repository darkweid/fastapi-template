"""A handler that waits on something slow must not keep a pooled connection idle in
transaction: a few such requests drain a worker's pool. Only a real engine and
`pg_stat_activity` can show it."""

import asyncio
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Request
import httpx2
import pytest
import pytest_asyncio
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from src.core.database.detached import detached_read
from src.core.database.session import get_session, get_unit_of_work
from src.core.database.uow import ApplicationUnitOfWork
from src.core.redis.dependencies import get_redis_client
from src.core.utils.security import password_hasher
from src.main.config import get_settings
from src.user.auth.dependencies import get_current_user
from src.user.enums import UserRole
from src.user.models import User
from src.user.repositories import UserRepository
from tests.factories.token_factory import build_access_token
from tests.fakes.redis import InMemoryRedis
from tests.helpers.providers import ProvideValue

pytestmark = pytest.mark.asyncio(loop_scope="session")

WAIT_SECONDS = 5


@dataclass
class SlowWork:
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    release: asyncio.Event = field(default_factory=asyncio.Event)


router = APIRouter()


async def get_named_user(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User | None:
    """A dependency that reads after authentication, the way a resolver of the
    object a path names does."""
    async with detached_read(session) as read:
        named = await UserRepository().get_single(session, username=user.username)
        read.detach(named)
    return named


@router.get("/slow")
async def wait_outside_any_unit_of_work(
    request: Request,
    user: Annotated[User, Depends(get_current_user)],
) -> dict[str, str]:
    work: SlowWork = request.app.state.slow_work
    work.entered.set()
    await work.release.wait()
    return {"email": user.email}


@router.get("/slow-dependency")
async def wait_after_a_dependency_read(
    request: Request,
    named: Annotated[User | None, Depends(get_named_user)],
) -> dict[str, str | None]:
    work: SlowWork = request.app.state.slow_work
    work.entered.set()
    await work.release.wait()
    return {"username": named.username if named else None}


@router.get("/after-rollback")
async def read_principal_after_a_rolled_back_unit_of_work(
    user: Annotated[User, Depends(get_current_user)],
    uow: Annotated[ApplicationUnitOfWork, Depends(get_unit_of_work)],
) -> dict[str, str]:
    async with uow:
        await uow.users.get_single(uow.session, id=user.id)
    return {"email": user.email}


class RequestSessions:
    """`get_session` on an engine of the test's own, so its pool counts only
    what the request under test checks out."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    async def __call__(self) -> AsyncGenerator[AsyncSession]:
        async with self._factory() as session:
            yield session


@pytest.fixture
def application_name() -> str:
    return f"auth-connection-{uuid4().hex[:12]}"


@pytest_asyncio.fixture(loop_scope="session")
async def request_engine(application_name: str) -> AsyncGenerator[AsyncEngine]:
    engine = create_async_engine(
        get_settings().postgres.dsn_async,
        connect_args={
            "statement_cache_size": 0,
            "server_settings": {"application_name": application_name},
        },
    )
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture(loop_scope="session")
async def stored_user(integration_engine: AsyncEngine) -> AsyncGenerator[User]:
    tag = f"auth-conn-{uuid4().hex[:12]}"
    async with AsyncSession(integration_engine, expire_on_commit=False) as session:
        user = await UserRepository().create(
            session,
            {
                "first_name": "Idle",
                "last_name": "Connection",
                "email": f"{tag}@example.com",
                "username": tag,
                "phone_number": "+10000000000",
                "password_hash": password_hasher.hash("integration-password"),
                "role": UserRole.VIEWER,
                "is_verified": True,
                "is_active": True,
            },
            commit=True,
        )
    yield user
    async with AsyncSession(integration_engine) as session:
        await session.execute(delete(User).where(User.id == user.id))
        await session.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def client(
    request_engine: AsyncEngine,
) -> AsyncGenerator[tuple[httpx2.AsyncClient, InMemoryRedis, SlowWork]]:
    redis = InMemoryRedis()
    work = SlowWork()
    app = FastAPI()
    app.include_router(router)
    app.state.slow_work = work
    app.dependency_overrides[get_session] = RequestSessions(request_engine)
    app.dependency_overrides[get_redis_client] = ProvideValue(redis)
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(
        transport=transport, base_url="http://testserver"
    ) as http_client:
        yield http_client, redis, work


async def _connection_states(engine: AsyncEngine, application_name: str) -> list[str]:
    async with engine.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT state FROM pg_stat_activity "
                "WHERE application_name = :name AND datname = current_database()"
            ),
            {"name": application_name},
        )
        return [row.state for row in rows]


@dataclass(frozen=True)
class HeldWhileWaiting:
    """What the request held while its handler waited, and its answer."""

    states: list[str]
    checked_out: int
    response: httpx2.Response


async def _wait_in_handler(
    client: tuple[httpx2.AsyncClient, InMemoryRedis, SlowWork],
    path: str,
    user: User,
    request_engine: AsyncEngine,
    integration_engine: AsyncEngine,
    application_name: str,
) -> HeldWhileWaiting:
    http_client, redis, work = client
    token = await build_access_token({"sub": str(user.id)}, redis)

    request = asyncio.create_task(
        http_client.get(path, headers={"Authorization": token})
    )
    entered = asyncio.create_task(work.entered.wait())
    try:
        # A request that fails before reaching the handler finishes first, and
        # its response below says why instead of a bare timeout.
        await asyncio.wait(
            {entered, request},
            timeout=WAIT_SECONDS,
            return_when=asyncio.FIRST_COMPLETED,
        )
        assert work.entered.is_set(), (await request).text

        states = await _connection_states(integration_engine, application_name)
        checked_out = request_engine.pool.checkedout()  # type: ignore[attr-defined]
    finally:
        entered.cancel()
        work.release.set()
        response = await asyncio.wait_for(request, WAIT_SECONDS)
    return HeldWhileWaiting(states=states, checked_out=checked_out, response=response)


async def test_slow_handler_after_authentication_holds_no_connection(
    client: tuple[httpx2.AsyncClient, InMemoryRedis, SlowWork],
    stored_user: User,
    request_engine: AsyncEngine,
    integration_engine: AsyncEngine,
    application_name: str,
) -> None:
    """A transaction begun by the auth dependency's SELECT would live until the
    response."""
    held = await _wait_in_handler(
        client,
        "/slow",
        stored_user,
        request_engine,
        integration_engine,
        application_name,
    )

    assert "idle in transaction" not in held.states
    assert held.checked_out == 0
    assert held.response.status_code == 200
    assert held.response.json() == {"email": stored_user.email}


async def test_slow_handler_after_a_dependency_read_holds_no_connection(
    client: tuple[httpx2.AsyncClient, InMemoryRedis, SlowWork],
    stored_user: User,
    request_engine: AsyncEngine,
    integration_engine: AsyncEngine,
    application_name: str,
) -> None:
    """Without `detached_read` the dependency's transaction lives for the handler's
    whole wait."""
    held = await _wait_in_handler(
        client,
        "/slow-dependency",
        stored_user,
        request_engine,
        integration_engine,
        application_name,
    )

    assert "idle in transaction" not in held.states
    assert held.checked_out == 0
    assert held.response.status_code == 200
    assert held.response.json() == {"username": stored_user.username}


async def test_principal_stays_readable_after_a_unit_of_work_rolls_back(
    client: tuple[httpx2.AsyncClient, InMemoryRedis, SlowWork],
    stored_user: User,
) -> None:
    """A rollback expires every instance its session holds. The principal must not be
    one of them, or the next attribute read lazy-loads outside any greenlet."""
    http_client, redis, _ = client
    token = await build_access_token({"sub": str(stored_user.id)}, redis)

    response = await http_client.get(
        "/after-rollback", headers={"Authorization": token}
    )

    assert response.status_code == 200
    assert response.json() == {"email": stored_user.email}
