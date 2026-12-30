import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from src.core.cache.memory_cache import InMemoryCache
from src.core.errors.exceptions import (
    InstanceProcessingException,
    TooManyRequestsException,
)
from src.core.schemas import TokenModel
from src.user.auth.realm import USER_AUTH_REALM
from src.user.auth.schemas import LoginUserModel
import src.user.auth.usecases.login as login_usecase
from src.user.auth.usecases.login import (
    INVALID_CREDENTIALS_MESSAGE,
    LOGIN_FAILURES_LIMIT,
    LOGIN_FAILURES_WINDOW_SECONDS,
    LoginUserUseCase,
)
from src.user.models import User
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession, FakeUnitOfWork
from tests.fakes.redis import InMemoryRedis

CREDENTIALS = LoginUserModel(email="user@example.com", password="plain-pass")


class FakeUserRepository:
    def __init__(self, user: User | None) -> None:
        self._user = user
        self.update = AsyncMock(return_value=user)

    async def get_single(
        self, session: FakeAsyncSession, **filters: object
    ) -> User | None:
        return self._user


def build_uow(user: User | None, session: FakeAsyncSession) -> FakeUnitOfWork:
    return FakeUnitOfWork(
        session=session,
        repositories={"users": FakeUserRepository(user)},
    )


@pytest.mark.asyncio
async def test_login_blocked_at_the_failure_limit_before_password_verify(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    """
    Given: the per-email failure counter has reached the limit.
    When: another login for that email arrives.
    Then: it answers 429 with the window's remaining TTL, without spending a
    password hash verification or touching the database.
    """
    user = build_user()
    uow = build_uow(user, fake_session)
    verify_mock = AsyncMock(return_value=True)
    monkeypatch.setattr(login_usecase, "verify_password", verify_mock)
    await fake_redis.setex(
        USER_AUTH_REALM.keys.login_failures("user@example.com"),
        600,
        str(LOGIN_FAILURES_LIMIT),
    )

    use_case = LoginUserUseCase(uow=uow, redis_client=fake_redis, cache=cache)

    with pytest.raises(TooManyRequestsException) as exc_info:
        await use_case.execute(
            login_usecase.LoginUserModel(
                email="user@example.com", password="plain-pass"
            )
        )

    assert exc_info.value.retry_after == 600
    verify_mock.assert_not_awaited()
    uow.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_wrong_password_increments_the_counter_and_arms_the_window(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    uow = build_uow(user, fake_session)
    verify_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(login_usecase, "verify_password", verify_mock)

    use_case = LoginUserUseCase(uow=uow, redis_client=fake_redis, cache=cache)

    with pytest.raises(InstanceProcessingException, match=INVALID_CREDENTIALS_MESSAGE):
        await use_case.execute(
            login_usecase.LoginUserModel(email="user@example.com", password="wrong")
        )

    failures_key = USER_AUTH_REALM.keys.login_failures("user@example.com")
    assert await fake_redis.get(failures_key) == "1"
    assert await fake_redis.ttl(failures_key) == LOGIN_FAILURES_WINDOW_SECONDS


@pytest.mark.asyncio
async def test_throttled_counter_without_ttl_reports_the_full_window(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    # A counter left without a TTL would otherwise lock the account out for good.
    user = build_user()
    uow = build_uow(user, fake_session)
    monkeypatch.setattr(login_usecase, "verify_password", AsyncMock(return_value=True))
    failures_key = USER_AUTH_REALM.keys.login_failures("user@example.com")
    await fake_redis.set(failures_key, str(LOGIN_FAILURES_LIMIT))

    use_case = LoginUserUseCase(uow=uow, redis_client=fake_redis, cache=cache)

    with pytest.raises(TooManyRequestsException) as exc_info:
        await use_case.execute(
            login_usecase.LoginUserModel(
                email="user@example.com", password="plain-pass"
            )
        )

    assert exc_info.value.retry_after == LOGIN_FAILURES_WINDOW_SECONDS
    assert await fake_redis.ttl(failures_key) == LOGIN_FAILURES_WINDOW_SECONDS


@pytest.mark.asyncio
async def test_later_failures_do_not_push_the_window_forward(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    uow = build_uow(user, fake_session)
    verify_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(login_usecase, "verify_password", verify_mock)
    failures_key = USER_AUTH_REALM.keys.login_failures("user@example.com")
    await fake_redis.setex(failures_key, 600, "3")

    use_case = LoginUserUseCase(uow=uow, redis_client=fake_redis, cache=cache)

    with pytest.raises(InstanceProcessingException, match=INVALID_CREDENTIALS_MESSAGE):
        await use_case.execute(
            login_usecase.LoginUserModel(email="user@example.com", password="wrong")
        )

    assert await fake_redis.get(failures_key) == "4"
    assert await fake_redis.ttl(failures_key) == 600


@pytest.mark.asyncio
async def test_unknown_email_also_increments_the_counter(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    # Counting unknown emails keeps the 429 from becoming an enumeration
    # oracle: a throttled answer never confirms the account exists.
    uow = build_uow(None, fake_session)
    verify_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(login_usecase, "verify_password", verify_mock)

    use_case = LoginUserUseCase(uow=uow, redis_client=fake_redis, cache=cache)

    with pytest.raises(InstanceProcessingException, match=INVALID_CREDENTIALS_MESSAGE):
        await use_case.execute(
            login_usecase.LoginUserModel(email="missing@example.com", password="x1")
        )

    failures_key = USER_AUTH_REALM.keys.login_failures("missing@example.com")
    assert await fake_redis.get(failures_key) == "1"


@pytest.mark.asyncio
async def test_successful_login_clears_the_counter(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    user = build_user()
    uow = build_uow(user, fake_session)
    monkeypatch.setattr(
        login_usecase, "needs_password_rehash", Mock(return_value=False)
    )
    monkeypatch.setattr(login_usecase, "verify_password", AsyncMock(return_value=True))
    monkeypatch.setattr(
        login_usecase,
        "issue_session_pair",
        AsyncMock(
            return_value=TokenModel(access_token="access", refresh_token="refresh")
        ),
    )
    failures_key = USER_AUTH_REALM.keys.login_failures("user@example.com")
    await fake_redis.setex(failures_key, 600, "3")

    use_case = LoginUserUseCase(uow=uow, redis_client=fake_redis, cache=cache)
    await use_case.execute(
        login_usecase.LoginUserModel(email="user@example.com", password="plain-pass")
    )

    assert await fake_redis.exists(failures_key) == 0


@pytest.mark.asyncio
async def test_admission_failure_with_correct_password_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    # A correct password on a blocked or unverified account is the real owner
    # knocking, not credential stuffing - it must not feed the throttle.
    user = build_user(is_verified=False)
    uow = build_uow(user, fake_session)
    monkeypatch.setattr(login_usecase, "verify_password", AsyncMock(return_value=True))
    failures_key = USER_AUTH_REALM.keys.login_failures("user@example.com")
    await fake_redis.set(failures_key, "3", ex=600)

    use_case = LoginUserUseCase(uow=uow, redis_client=fake_redis, cache=cache)

    with pytest.raises(InstanceProcessingException, match=INVALID_CREDENTIALS_MESSAGE):
        await use_case.execute(CREDENTIALS)

    assert await fake_redis.get(failures_key) == "3"


async def test_parallel_wrong_passwords_share_one_limit(
    monkeypatch: pytest.MonkeyPatch, fake_redis: InMemoryRedis, cache: InMemoryCache
) -> None:
    """Counting a guess only after its hash lets every guess in flight pass."""
    user = build_user()
    hashed = 0

    async def refuse(*_: object) -> bool:
        nonlocal hashed
        hashed += 1
        await asyncio.sleep(0.01)
        return False

    monkeypatch.setattr(login_usecase, "verify_password", refuse)

    results = await asyncio.gather(
        *(
            LoginUserUseCase(
                build_uow(user, FakeAsyncSession()), fake_redis, cache
            ).execute(CREDENTIALS)
            for _ in range(60)
        ),
        return_exceptions=True,
    )

    assert hashed == LOGIN_FAILURES_LIMIT
    refusals = [r for r in results if isinstance(r, TooManyRequestsException)]
    assert len(refusals) == 60 - LOGIN_FAILURES_LIMIT


@pytest.mark.parametrize("broken", ["read", "hasher", "recheck", "session", "commit"])
async def test_an_outage_gives_the_slot_back(
    broken: str,
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    """25 sign-ins during an outage must not lock the account out after it."""
    uow = build_uow(build_user(), fake_session)
    outage = AsyncMock(side_effect=ConnectionError("down"))
    monkeypatch.setattr(login_usecase, "verify_password", AsyncMock(return_value=True))
    if broken == "read":
        monkeypatch.setattr(uow.users, "get_single", outage)
    elif broken == "hasher":
        monkeypatch.setattr(login_usecase, "verify_password", outage)
    elif broken == "recheck":
        monkeypatch.setattr(login_usecase, "password_still_matches", outage)
    elif broken == "session":
        monkeypatch.setattr(login_usecase, "issue_session_pair", outage)
    else:
        monkeypatch.setattr(uow, "commit", outage)
    failures_key = USER_AUTH_REALM.keys.login_failures("user@example.com")
    await fake_redis.set(failures_key, "3", ex=600)

    with pytest.raises(ConnectionError, match="down"):
        await LoginUserUseCase(uow, fake_redis, cache).execute(CREDENTIALS)

    # The failed commit comes after the sign-in cleared the window.
    expected = None if broken == "commit" else "3"
    assert await fake_redis.get(failures_key) == expected


async def test_a_slot_that_cannot_be_returned_hides_no_error(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    """The first failure says what broke, and decides the answer."""
    uow = build_uow(build_user(), fake_session)
    monkeypatch.setattr(
        login_usecase, "verify_password", AsyncMock(side_effect=MemoryError("hasher"))
    )
    use_case = LoginUserUseCase(uow, fake_redis, cache)
    give_back = AsyncMock(side_effect=RedisConnectionError("down"))
    monkeypatch.setattr(use_case.throttle, "give_back", give_back)

    with pytest.raises(MemoryError, match="hasher"):
        await use_case.execute(CREDENTIALS)

    give_back.assert_awaited_once()


async def test_a_refused_password_keeps_its_slot_when_its_record_fails(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    uow = build_uow(build_user(), fake_session)
    monkeypatch.setattr(login_usecase, "verify_password", AsyncMock(return_value=False))
    monkeypatch.setattr(uow, "commit", AsyncMock(side_effect=ConnectionError("down")))

    with pytest.raises(ConnectionError, match="down"):
        await LoginUserUseCase(uow, fake_redis, cache).execute(CREDENTIALS)

    failures_key = USER_AUTH_REALM.keys.login_failures("user@example.com")
    assert await fake_redis.get(failures_key) == "1"


async def test_a_cancelled_sign_in_keeps_its_slot(
    monkeypatch: pytest.MonkeyPatch,
    fake_session: FakeAsyncSession,
    fake_redis: InMemoryRedis,
    cache: InMemoryCache,
) -> None:
    """Its hash still runs on the executor, so dropped connections would
    otherwise buy unlimited hashing."""
    hashing = asyncio.Event()

    async def hang(*_: object) -> bool:
        hashing.set()
        await asyncio.Event().wait()
        return True

    monkeypatch.setattr(login_usecase, "verify_password", hang)
    uow = build_uow(build_user(), fake_session)
    attempt = asyncio.create_task(
        LoginUserUseCase(uow, fake_redis, cache).execute(CREDENTIALS)
    )
    await hashing.wait()
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt

    failures_key = USER_AUTH_REALM.keys.login_failures("user@example.com")
    assert await fake_redis.get(failures_key) == "1"
