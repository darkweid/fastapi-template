from functools import partial
from uuid import UUID

from src.core.cache.interface import Cache
from src.core.database.uow import ApplicationUnitOfWork
from src.user.cache_keys import user_cache_keys


async def invalidate_cached_user(
    uow: ApplicationUnitOfWork, cache: Cache, user_id: UUID
) -> None:
    """
    Invalidate now and once more after the commit.

    The first covers a crash: when the transaction rolls back it only costs a cold
    cache. The second retires what a reader cached from the old row before the
    commit, and the reservation of one still computing from it.
    """
    namespace = user_cache_keys.namespace(user_id)
    await cache.invalidate(namespace)
    uow.add_after_commit_hook(partial(cache.invalidate, namespace))
