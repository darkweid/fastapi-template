from sqlalchemy.ext.asyncio import AsyncSession

from src.core.services import BaseService
from src.user.models import User
from src.user.repositories import UserRepository
from src.user.schemas import UserSummaryViewModel


class UserService(BaseService[User, UserRepository, UserSummaryViewModel]):
    def __init__(
        self,
        repository: UserRepository,
        session: AsyncSession,
    ):
        super().__init__(repository, session, response_schema=UserSummaryViewModel)
