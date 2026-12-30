from uuid import UUID

from fastapi import Request

from src.core.cache.interface import CacheKey

# On every user entry: a write that touches many users flushes them all with one
# `cache.invalidate_tags(USER_CACHE_TAG)`.
USER_CACHE_TAG = "users"


class UserCacheKeys:
    def namespace(self, user_id: UUID | str) -> str:
        # Every spelling FastAPI accepts for a UUID path parameter collapses to
        # the namespace an invalidation addresses.
        return f"user:{UUID(str(user_id))}"

    def summary(self, user_id: UUID | str) -> CacheKey:
        return CacheKey(
            namespace=self.namespace(user_id),
            suffix="summary",
            tags=(USER_CACHE_TAG,),
        )


user_cache_keys = UserCacheKeys()


def user_summary_route_key(request: Request) -> CacheKey:
    return user_cache_keys.summary(request.path_params["user_id"])
