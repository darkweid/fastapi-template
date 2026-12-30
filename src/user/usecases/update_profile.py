from typing import Annotated
from uuid import UUID

from fastapi import Depends

from loggers import get_logger
from src.core.cache.interface import Cache
from src.core.cache.runtime import get_cache
from src.core.database.session import get_unit_of_work
from src.core.database.uow import ApplicationUnitOfWork
from src.core.errors.exceptions import InstanceNotFoundException
from src.event_log.actor import Actor
from src.event_log.changes import changed_fields
from src.user.cache_invalidation import invalidate_cached_user
from src.user.events import UserProfileUpdated
from src.user.schemas import UserProfileUpdateModel, UserProfileViewModel

logger = get_logger(__name__)


class UpdateUserProfileUseCase:
    """Update the profile fields the request carries.

    An empty body still bumps the cache namespace: a spurious bump costs a cold
    cache, a skipped one could cost a stale read.
    """

    def __init__(
        self,
        uow: ApplicationUnitOfWork,
        cache: Cache,
    ) -> None:
        self.uow = uow
        self.cache = cache

    async def execute(
        self, data: UserProfileUpdateModel, user_id: UUID, actor: Actor
    ) -> UserProfileViewModel:
        update_data = data.model_dump(exclude_unset=True)
        async with self.uow as uow:
            stored_user = await uow.users.get_single(
                uow.session, for_update=True, id=user_id
            )
            if not stored_user:
                raise InstanceNotFoundException("User not found.")
            # Before `update()` overwrites the loaded values.
            changes = changed_fields(stored_user, update_data)
            updated_user = await uow.users.update(uow.session, update_data, id=user_id)
            if not updated_user:
                raise InstanceNotFoundException("User not found.")
            await uow.flush()
            await invalidate_cached_user(uow, self.cache, user_id)
            if changes:
                await uow.publish(
                    actor,
                    UserProfileUpdated(object_id=user_id, fields=sorted(changes)),
                )
            await uow.commit()
            logger.debug("[UpdateUserProfile] user %s profile updated.", user_id)
            return UserProfileViewModel.model_validate(updated_user)


def get_update_user_profile_use_case(
    uow: Annotated[ApplicationUnitOfWork, Depends(get_unit_of_work)],
    cache: Annotated[Cache, Depends(get_cache)],
) -> UpdateUserProfileUseCase:
    return UpdateUserProfileUseCase(uow=uow, cache=cache)
