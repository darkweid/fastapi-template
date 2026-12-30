from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock

from pydantic import ValidationError
import pytest

from scripts.app import create_admin
from scripts.app.create_admin import (
    _AdminCredentialsModel,
    ensure_admin,
    logger as create_admin_logger,
    main,
)
from src.core.cache.memory_cache import InMemoryCache
from src.core.utils.security import is_password_hash, verify_password
from src.event_log.actor import Actor
from src.user.auth.realm import USER_AUTH_REALM
from src.user.cache_keys import user_cache_keys
from src.user.enums import UserRole
from src.user.events import UserRoleGranted
from src.user.models import User
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession, FakeUnitOfWork
from tests.fakes.redis import InMemoryRedis
from tests.helpers.logs import capture_logger

STRONG_PASSWORD = "StrongPass1!"
WEAK_PASSWORD = "weak"
INVALID_EMAIL = "not-an-email"
CREATED = build_user()


class FakeUsersRepository:
    def __init__(self, user: User | None) -> None:
        self.get_single = AsyncMock(return_value=user)
        self.create = AsyncMock(return_value=CREATED)
        self.update = AsyncMock(return_value=user)


def build_uow(
    session: FakeAsyncSession, users_repo: FakeUsersRepository
) -> FakeUnitOfWork:
    return FakeUnitOfWork(session=session, repositories={"users": users_repo})


Create = Callable[..., Awaitable[None]]


@pytest.fixture
def create(fake_redis: InMemoryRedis, cache: InMemoryCache) -> Create:
    async def run(uow: FakeUnitOfWork, **overrides: str) -> None:
        await ensure_admin(
            uow,
            fake_redis,
            cache,
            **{
                "email": "admin@example.com",
                "password": STRONG_PASSWORD,
                "first_name": "Admin",
                "last_name": "User",
                "username": "admin",
                "phone_number": "+10000000000",
                **overrides,
            },
        )

    return run


async def test_ensure_admin_creates_when_absent(
    fake_session: FakeAsyncSession, create: Create
) -> None:
    users_repo = FakeUsersRepository(user=None)
    uow = build_uow(fake_session, users_repo)

    await create(uow, email="Admin@Example.com")

    users_repo.get_single.assert_awaited_once()
    assert users_repo.get_single.await_args.kwargs["email"] == "admin@example.com"
    users_repo.update.assert_not_awaited()
    users_repo.create.assert_awaited_once()

    session_arg, data = users_repo.create.await_args.args
    assert session_arg is fake_session
    assert data["email"] == "admin@example.com"
    assert data["username"] == "admin"
    assert data["role"] == UserRole.ADMIN
    assert data["is_active"] is True
    assert data["is_verified"] is True
    assert is_password_hash(data["password_hash"])
    [(actor, event)] = uow.published
    assert actor == Actor.system()
    assert event == UserRoleGranted(object_id=CREATED.id, role=UserRole.ADMIN)
    uow.commit.assert_awaited_once()


@pytest.mark.parametrize("is_verified", [False, True])
async def test_ensure_admin_replaces_the_password_of_an_account_it_promotes(
    is_verified: bool, fake_session: FakeAsyncSession, create: Create
) -> None:
    """Registration is open before the first admin exists, so a stranger may hold
    the operator's address; keeping their password would make them the admin."""
    existing = build_user(
        email="admin@example.com",
        role=UserRole.VIEWER,
        is_active=False,
        is_verified=is_verified,
    )
    users_repo = FakeUsersRepository(user=existing)
    uow = build_uow(fake_session, users_repo)

    await create(uow)

    users_repo.create.assert_not_awaited()
    data = users_repo.update.await_args.args[1]
    assert await verify_password(STRONG_PASSWORD, data.pop("password_hash"))
    assert data == {"role": UserRole.ADMIN, "is_active": True, "is_verified": True}
    assert [actor for actor, _ in uow.published] == [Actor.system()] * 2
    assert uow.published_codes == ["user.password_reset", "user.role_granted"]
    uow.commit.assert_awaited_once()


async def test_a_promoted_account_is_not_locked_out_by_earlier_guesses(
    fake_session: FakeAsyncSession, fake_redis: InMemoryRedis, create: Create
) -> None:
    """The window counts guesses at a password that is gone."""
    failures = USER_AUTH_REALM.keys.login_failures("admin@example.com")
    await fake_redis.set(failures, "25", ex=600)
    users_repo = FakeUsersRepository(user=build_user(email="admin@example.com"))

    await create(build_uow(fake_session, users_repo))

    assert await fake_redis.exists(failures) == 0


async def test_a_promotion_drops_the_cached_account_before_and_after_its_commit(
    fake_session: FakeAsyncSession, cache: InMemoryCache, create: Create
) -> None:
    """A reader between the two caches the old role again."""
    existing = build_user(email="admin@example.com")
    uow = build_uow(fake_session, FakeUsersRepository(user=existing))
    key = user_cache_keys.summary(existing.id)
    await cache.set(key, {"role": "old"}, ttl=60)
    commit = uow.commit
    seen_at_commit: list[object] = []

    async def commit_beside_a_reader() -> None:
        seen_at_commit.append(await cache.get(key))
        await cache.set(key, {"role": "old"}, ttl=60)
        await commit()

    uow.commit = AsyncMock(side_effect=commit_beside_a_reader)

    await create(uow)

    assert seen_at_commit == [None]
    assert await cache.get(key) is None


async def test_ensure_admin_leaves_an_admin_alone_and_says_so(
    fake_session: FakeAsyncSession, create: Create, caplog: pytest.LogCaptureFixture
) -> None:
    """Run again by mistake, it must not sign the admin out or reset a password."""
    users_repo = FakeUsersRepository(user=build_user(role=UserRole.ADMIN))
    uow = build_uow(fake_session, users_repo)

    with capture_logger(caplog, create_admin_logger):
        await create(uow)

    users_repo.create.assert_not_awaited()
    users_repo.update.assert_not_awaited()
    uow.commit.assert_not_awaited()
    assert uow.published == []
    assert "ADMIN_PASSWORD was not applied" in caplog.text


@pytest.mark.parametrize(
    "invalid",
    [
        {"password": WEAK_PASSWORD},
        # Login validates the address the same way, so nobody could sign in.
        {"email": INVALID_EMAIL},
    ],
    ids=["password", "email"],
)
async def test_ensure_admin_rejects_invalid_credentials_before_db_access(
    invalid: dict[str, str], fake_session: FakeAsyncSession, create: Create
) -> None:
    users_repo = FakeUsersRepository(user=None)
    uow = build_uow(fake_session, users_repo)

    with pytest.raises(ValidationError):
        await create(uow, **invalid)

    users_repo.get_single.assert_not_awaited()
    users_repo.create.assert_not_awaited()
    users_repo.update.assert_not_awaited()
    uow.commit.assert_not_awaited()


async def test_a_promotion_ignores_the_profile_arguments(
    fake_session: FakeAsyncSession, create: Create
) -> None:
    """The username defaults to the local part of the address, which may be one
    the API refuses."""
    users_repo = FakeUsersRepository(user=build_user(email="ops+a@example.com"))
    uow = build_uow(fake_session, users_repo)

    await create(uow, email="ops+a@example.com", username="ops+a")

    uow.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("ADMIN_USERNAME", "u" * 61),
        ("ADMIN_FIRST_NAME", "A" * 51),
        ("ADMIN_LAST_NAME", "A" * 51),
        ("ADMIN_PHONE", "+" + "1" * 20),
    ],
)
async def test_main_names_a_profile_value_the_api_would_refuse(
    variable: str,
    value: str,
    fake_session: FakeAsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One over the column's length would end in a driver traceback."""
    users_repo = FakeUsersRepository(user=None)
    monkeypatch.setattr(
        create_admin,
        "ApplicationUnitOfWork",
        lambda _: build_uow(fake_session, users_repo),
    )
    monkeypatch.setattr(create_admin, "create_redis_client", lambda _: InMemoryRedis())
    monkeypatch.setenv("ADMIN_EMAIL", "admin@example.com")
    monkeypatch.setenv("ADMIN_PASSWORD", STRONG_PASSWORD)
    monkeypatch.setenv(variable, value)

    with pytest.raises(SystemExit) as stopped:
        await main()

    assert stopped.value.code == 2
    assert f"Invalid {variable}:" in capsys.readouterr().err
    users_repo.create.assert_not_awaited()


def test_password_validation_message_does_not_echo_password() -> None:
    with pytest.raises(ValidationError) as exc_info:
        _AdminCredentialsModel(email="admin@example.com", password=WEAK_PASSWORD)

    message = exc_info.value.errors()[0]["msg"]
    assert WEAK_PASSWORD not in message


def test_email_validation_message_does_not_echo_password() -> None:
    with pytest.raises(ValidationError) as exc_info:
        _AdminCredentialsModel(email=INVALID_EMAIL, password=WEAK_PASSWORD)

    for error in exc_info.value.errors():
        assert WEAK_PASSWORD not in error["msg"]


@pytest.mark.asyncio
async def test_main_exits_with_usage_when_email_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ADMIN_EMAIL", raising=False)
    monkeypatch.setenv("ADMIN_PASSWORD", STRONG_PASSWORD)

    with pytest.raises(SystemExit) as exc_info:
        await main()

    assert exc_info.value.code == 2
    assert "Usage:" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_main_exits_with_usage_when_password_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ADMIN_EMAIL", "admin@example.com")
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)

    with pytest.raises(SystemExit) as exc_info:
        await main()

    assert exc_info.value.code == 2
    assert "Usage:" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_main_exits_2_for_invalid_email(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ADMIN_EMAIL", INVALID_EMAIL)
    monkeypatch.setenv("ADMIN_PASSWORD", STRONG_PASSWORD)

    with pytest.raises(SystemExit) as exc_info:
        await main()

    assert exc_info.value.code == 2
    assert "Invalid ADMIN_EMAIL:" in capsys.readouterr().err
