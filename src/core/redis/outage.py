from redis import exceptions as redis_exc

UNREACHABLE_ERRORS = (redis_exc.ConnectionError, redis_exc.TimeoutError)
OUTAGE_ERRORS = (
    *UNREACHABLE_ERRORS,
    redis_exc.OutOfMemoryError,
    redis_exc.ReadOnlyError,
)
# redis-py has no class for these answers.
OUTAGE_PREFIXES = ("MISCONF ", "NOREPLICAS ")


def is_redis_outage(error: redis_exc.RedisError) -> bool:
    """True for a Redis that is unreachable, busy, or refusing writes: out of memory,
    unable to persist (`MISCONF`), demoted (`READONLY`) or short of replicas.

    Any other error, a broken script above all, is a bug and must not hide behind a
    fake outage.
    """
    return isinstance(error, OUTAGE_ERRORS) or str(error).startswith(OUTAGE_PREFIXES)
