from redis import exceptions as redis_exc

UNREACHABLE_ERRORS = (redis_exc.ConnectionError, redis_exc.TimeoutError)
OUTAGE_ERRORS = (
    *UNREACHABLE_ERRORS,
    redis_exc.OutOfMemoryError,
    redis_exc.ReadOnlyError,
)


def is_redis_outage(error: redis_exc.RedisError) -> bool:
    """
    True for a Redis that is unreachable, busy or refusing writes: out of memory
    (`OOM`), unable to persist (`MISCONF`) or demoted to a replica (`READONLY`).

    Any other error, a broken script above all, is a bug: swallowed, it would stay
    hidden behind a fake outage.
    """
    if isinstance(error, OUTAGE_ERRORS):
        return True
    # redis-py has no class for this one.
    return str(error).startswith("MISCONF ")
