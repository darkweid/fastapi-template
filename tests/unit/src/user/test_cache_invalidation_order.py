"""Where the account flows drop the cached user, next to the Redis state they end.

The cache may live on a Redis of its own, so the one can refuse while the other works.
"""

from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock

import pytest

from scripts.app.create_admin import ensure_admin
from src.core.auth.session_issuance import issue_session_pair
from src.core.cache.memory_cache import InMemoryCache
from src.core.errors.exceptions import ServiceUnavailableException
from src.event_log.actor import Actor
from src.user.auth.realm import (
    RESET_PASSWORD_PURPOSE,
    USER_AUTH_REALM,
    VERIFICATION_PURPOSE,
)
from src.user.auth.schemas import (
    ResetPasswordModel,
    UserNewPassword,
    VerifyEmailRequestModel,
)
from src.user.auth.usecases.reset_password_confirm import ResetPasswordConfirmUseCase
from src.user.auth.usecases.verify_email import VerifyEmailUseCase
from src.user.cache_keys import user_cache_keys
from src.user.usecases.update_password import UpdateUserPasswordUseCase
from tests.factories.token_factory import (
    build_reset_password_token,
    build_verification_token,
)
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession, FakeUnitOfWork
from tests.fakes.redis import InMemoryRedis

OLD = "CurrentPass1!"
NEW = "StrongPass1!"
KEYS = USER_AUTH_REALM.keys

each_flow = pytest.mark.parametrize("flow", ["verify", "reset", "change", "promote"])


class Scene:
    """An account with a session, a mailed link and a cached summary."""

    def __init__(self, redis: InMemoryRedis, cache: InMemoryCache, flow: str) -> None:
        self.redis = redis
        self.cache = cache
        self.flow = flow
        self.user = build_user(password=OLD, is_verified=flow != "verify")
        self.key = user_cache_keys.summary(self.user.id)
        users = AsyncMock()
        users.get_single.return_value = self.user
        users.update.return_value = self.user
        self.uow = FakeUnitOfWork(
            session=FakeAsyncSession(), repositories={"users": users}
        )

    async def prepare(self) -> Callable[[], Awaitable[object]]:
        await issue_session_pair(
            realm=USER_AUTH_REALM,
            subject_id=str(self.user.id),
            redis_client=self.redis,
        )
        await self.redis.set(KEYS.login_failures(self.user.email), "3", ex=600)
        claims = {"email": self.user.email}
        verification = await build_verification_token(claims, self.redis)
        reset = await build_reset_password_token(claims, self.redis)
        await self.cache.set(self.key, {"name": "old"}, ttl=60)
        parts = (self.uow, self.redis, self.cache)
        flows: dict[str, Callable[[], Awaitable[object]]] = {
            "verify": lambda: VerifyEmailUseCase(*parts).execute(
                VerifyEmailRequestModel(token=verification, password=OLD)
            ),
            "reset": lambda: ResetPasswordConfirmUseCase(*parts).execute(
                ResetPasswordModel(token=reset, password=NEW)
            ),
            "change": lambda: UpdateUserPasswordUseCase(*parts).execute(
                UserNewPassword(current_password=OLD, password=NEW),
                self.user.id,
                Actor.user(self.user.id),
            ),
            "promote": lambda: ensure_admin(
                *parts,
                email=self.user.email,
                password=NEW,
                first_name="Admin",
                last_name="User",
                username="admin",
                phone_number="+10000000000",
            ),
        }
        return flows[self.flow]


@pytest.fixture
def scene(fake_redis: InMemoryRedis, cache: InMemoryCache, flow: str) -> Scene:
    return Scene(fake_redis, cache, flow)


@each_flow
async def test_a_refused_invalidation_ends_no_session_and_no_link(scene: Scene) -> None:
    """Raised after them, it rolled the change back and left the user signed out with
    a spent link."""
    run = await scene.prepare()
    before = set(scene.redis.keys_snapshot())
    scene.cache.invalidate = AsyncMock(  # type: ignore[method-assign]
        side_effect=ServiceUnavailableException("refused")
    )

    with pytest.raises(ServiceUnavailableException):
        await run()

    scene.uow.commit.assert_not_awaited()
    lost = before - set(scene.redis.keys_snapshot())
    # The reset link names its account only once it is spent.
    spent = KEYS.one_time(RESET_PASSWORD_PURPOSE, scene.user.email)
    assert lost == ({spent} if scene.flow == "reset" else set())
    assert KEYS.one_time(VERIFICATION_PURPOSE, scene.user.email) in before


@each_flow
async def test_nothing_read_before_the_commit_is_cached_after_it(scene: Scene) -> None:
    """The first invalidation comes long before the commit, so a reader has time to
    store the old row again, or to be still computing from it."""
    run = await scene.prepare()
    commit = scene.uow.commit
    pending = []

    async def commit_beside_readers() -> None:
        assert await scene.cache.get(scene.key) is None
        await scene.cache.set(scene.key, {"name": "old"}, ttl=60)
        pending.append(await scene.cache.reserve(scene.key))
        await commit()

    scene.uow.commit = AsyncMock(side_effect=commit_beside_readers)

    await run()

    assert await scene.cache.get(scene.key) is None
    await scene.cache.set_reserved(scene.key, '{"name": "old"}', pending[0], ttl=60)
    assert await scene.cache.get(scene.key) is None
