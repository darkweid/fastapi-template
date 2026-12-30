from uuid import uuid4

from src.user.services import UserService
from tests.factories.user_factory import build_user
from tests.fakes.db import FakeAsyncSession
from tests.fakes.users import FakeUsersRepository


async def test_user_service_get_single(fake_session: FakeAsyncSession) -> None:
    user = build_user()
    service = UserService(FakeUsersRepository(user), fake_session)

    assert await service.get_single(id=user.id) is user
    assert await service.get_single(id=uuid4()) is None
