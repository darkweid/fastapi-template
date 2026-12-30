from datetime import timedelta
from unittest.mock import AsyncMock

import jwt
import pytest

from src.core.auth.errors import InvalidCredentialsError
from src.core.cache.memory_cache import InMemoryCache
from src.core.schemas import SuccessResponse
from src.core.utils import security
from src.core.utils.datetime_utils import get_utc_now
from src.core.utils.security import password_hasher
from src.main.config import config
from src.user.auth.realm import USER_AUTH_REALM, VERIFICATION_PURPOSE
from src.user.auth.schemas import ResetPasswordModel, VerifyEmailRequestModel
from src.user.auth.usecases import verify_email
from src.user.auth.usecases.reset_password_confirm import ResetPasswordConfirmUseCase
from src.user.auth.usecases.verify_email import VerifyEmailUseCase
from src.user.cache_keys import user_cache_keys
from src.user.models import User
from tests.factories.token_factory import (
    build_reset_password_token,
    build_verification_token,
)
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession, FakeUnitOfWork
from tests.fakes.redis import InMemoryRedis

PASSWORD = "ChosenPass1!"
OTHER = "AnotherPass1!"

VERIFIED = SuccessResponse(success=True)
REFUSED = SuccessResponse(success=False)


class Account:
    """One account behind a mailed link; each request gets a unit of its own."""

    def __init__(self, redis: InMemoryRedis, cache: InMemoryCache) -> None:
        self.redis = redis
        self.cache = cache
        self.user: User = build_user(is_verified=False, password=PASSWORD)
        self.users = AsyncMock()
        self.users.get_single.return_value = self.user
        self.users.update.side_effect = self._update
        self.uow = self.new_uow()

    async def _update(self, _: object, data: dict[str, object], **__: object) -> User:
        for name, value in data.items():
            setattr(self.user, name, value)
        return self.user

    def new_uow(self) -> FakeUnitOfWork:
        return FakeUnitOfWork(
            session=FakeAsyncSession(), repositories={"users": self.users}
        )

    async def link(self) -> str:
        return await build_verification_token({"email": self.user.email}, self.redis)

    async def link_is_live(self) -> bool:
        key = USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, self.user.email)
        return bool(await self.redis.exists(key))

    async def verify(self, token: str, password: str = PASSWORD) -> SuccessResponse:
        self.uow = self.new_uow()
        return await VerifyEmailUseCase(self.uow, self.redis, self.cache).execute(
            VerifyEmailRequestModel(token=token, password=password)
        )


@pytest.fixture
def account(fake_redis: InMemoryRedis, cache: InMemoryCache) -> Account:
    return Account(fake_redis, cache)


@pytest.fixture
def hasher(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Counts Argon2 runs, those under the row lock included."""
    spy = AsyncMock(wraps=security.verify_password)
    monkeypatch.setattr(verify_email, "verify_password", spy)
    monkeypatch.setattr(security, "verify_password", spy)
    return spy


async def test_link_and_password_verify_the_account(
    account: Account, hasher: AsyncMock
) -> None:
    cache_key = user_cache_keys.summary(account.user.id)
    await account.cache.set(cache_key, {"name": "stale"}, ttl=60)
    invalidate = AsyncMock(wraps=account.cache.invalidate)
    account.cache.invalidate = invalidate  # type: ignore[method-assign]
    token = await account.link()

    assert await account.verify(token) == VERIFIED

    assert account.user.is_verified
    assert not await account.link_is_live()
    account.uow.commit.assert_awaited_once()
    # Pre-commit bump plus the after-commit hook's second bump.
    assert invalidate.await_count == 2
    assert await account.cache.get(cache_key) is None
    [(actor, event)] = account.uow.published
    assert actor.actor_id == account.user.id
    assert event.code == "user.email_verified"
    assert hasher.await_count == 1

    assert await account.verify(token) == REFUSED


async def test_a_wrong_password_keeps_the_link(account: Account) -> None:
    """A typo must not cost the owner a new mail."""
    token = await account.link()

    with pytest.raises(InvalidCredentialsError):
        await account.verify(token, OTHER)

    assert not account.user.is_verified
    assert await account.link_is_live()
    assert account.uow.published == []
    account.uow.commit.assert_not_awaited()

    assert await account.verify(token) == VERIFIED


async def test_the_owner_of_an_address_a_stranger_registered(
    account: Account,
) -> None:
    """The link alone must not activate an account whose password a stranger
    chose; a reset gives it to the owner and shuts the stranger out."""
    owner_password = OTHER
    token = await account.link()

    with pytest.raises(InvalidCredentialsError):
        await account.verify(token, owner_password)
    assert not account.user.is_verified

    reset_token = await build_reset_password_token(
        {"email": account.user.email}, account.redis
    )
    result = await ResetPasswordConfirmUseCase(
        account.new_uow(), account.redis, account.cache
    ).execute(ResetPasswordModel(token=reset_token, password=owner_password))

    assert result.success
    assert account.user.is_verified
    assert await security.verify_password(owner_password, account.user.password_hash)


@pytest.mark.parametrize("kind", ["junk", "expired", "spent", "superseded"])
async def test_a_dead_token_costs_no_read_and_no_hash(
    kind: str, account: Account, hasher: AsyncMock
) -> None:
    """Otherwise anyone could make the server run Argon2 without a link."""
    if kind == "junk":
        token = "junk"
    elif kind == "expired":
        issued = get_utc_now() - timedelta(hours=2)
        token = jwt.encode(
            {
                "identifier": account.user.email,
                "mode": "verification_token",
                "jti": "jti",
                "iat": issued,
                "exp": issued + timedelta(hours=1),
                "iss": config.jwt.JWT_ISSUER,
                "aud": config.jwt.JWT_AUDIENCE,
                "sub": account.user.email,
            },
            config.jwt.JWT_USER_VERIFY_SECRET_KEY,
            config.jwt.ALGORITHM,
        )
    else:
        token = await account.link()
        if kind == "superseded":
            await account.link()
        else:
            await account.redis.delete(
                USER_AUTH_REALM.keys.one_time(VERIFICATION_PURPOSE, account.user.email)
            )

    assert await account.verify(token) == REFUSED

    hasher.assert_not_awaited()
    account.users.get_single.assert_not_awaited()


@pytest.mark.parametrize("state", ["missing", "blocked", "blocked_verified"])
async def test_a_missing_or_blocked_account_answers_like_a_dead_token(
    state: str, account: Account, hasher: AsyncMock
) -> None:
    """A blocked account that is already verified too: success would confirm it."""
    token = await account.link()
    if state == "missing":
        account.users.get_single.return_value = None
    account.user.is_active = False
    account.user.is_verified = state == "blocked_verified"

    assert await account.verify(token, OTHER) == REFUSED

    hasher.assert_not_awaited()
    account.users.update.assert_not_awaited()
    assert account.uow.published == []


async def test_an_already_verified_account_answers_success_without_a_hash(
    account: Account, hasher: AsyncMock
) -> None:
    """No password verdict: a live link must not test passwords of an account
    that can sign in."""
    token = await account.link()
    account.user.is_verified = True

    assert await account.verify(token, OTHER) == VERIFIED

    hasher.assert_not_awaited()
    account.users.update.assert_not_awaited()
    assert account.uow.published == []


@pytest.mark.parametrize("submitted", [PASSWORD, OTHER])
async def test_a_password_changed_before_the_lock_is_judged_by_the_new_hash(
    submitted: str, account: Account
) -> None:
    """The first check saw the submitted password match; the locked row decides."""
    before = build_user(user_id=account.user.id, is_verified=False, password=submitted)
    account.user.password_hash = password_hasher.hash(PASSWORD)
    account.users.get_single.side_effect = [before, account.user]
    token = await account.link()

    if submitted == PASSWORD:
        assert await account.verify(token) == VERIFIED
    else:
        with pytest.raises(InvalidCredentialsError):
            await account.verify(token, submitted)

    assert account.user.is_verified is (submitted == PASSWORD)
    assert await account.link_is_live() is (submitted != PASSWORD)
    assert account.users.get_single.await_args.kwargs == {
        "for_update": True,
        "populate_existing": True,
        "email": account.user.email,
    }


async def test_a_link_superseded_during_the_hash_verifies_nothing(
    account: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The read of the token claims nothing, so the claim itself must decide."""
    token = await account.link()

    async def verify(*_: object) -> bool:
        await account.link()
        return True

    monkeypatch.setattr(verify_email, "verify_password", verify)

    assert await account.verify(token) == REFUSED

    assert not account.user.is_verified
    assert await account.link_is_live()
    account.uow.commit.assert_not_awaited()


async def test_a_row_gone_at_the_update_is_not_verified(account: Account) -> None:
    account.users.update.side_effect = None
    account.users.update.return_value = None

    assert await account.verify(await account.link()) == REFUSED

    assert account.uow.published == []
    account.uow.commit.assert_not_awaited()


async def test_a_failed_commit_keeps_the_link_spent(
    account: Account, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Handing it back would let a second request through on one link."""
    token = await account.link()
    uow = account.new_uow()
    uow.commit = AsyncMock(side_effect=RuntimeError("db down"))
    monkeypatch.setattr(account, "new_uow", lambda: uow)

    with pytest.raises(RuntimeError, match="db down"):
        await account.verify(token)

    assert not await account.link_is_live()
    uow.rollback.assert_awaited()
