import asyncio
from collections.abc import Callable
from functools import wraps
import inspect
import random
import time
from typing import Any, TypeVar, cast

from loggers import get_logger
from src.core.errors.describe import describe_error

logger = get_logger(__name__)


F = TypeVar("F", bound=Callable[..., Any])


def with_retries(
    retry_on: type[Exception] | tuple[type[Exception], ...],
    *,
    max_attempts: int = 3,
    delay: float = 2,
    rng: Callable[[], float] = random.random,
) -> Callable[[F], F]:
    """
    Call a sync or async function again when it raises one of `retry_on`, after a
    pause of `delay * attempt` seconds, of which a random part up to a half is
    taken off so that callers that failed together spread out. Any other exception
    propagates at once, and the last one does when the attempts run out.

    `max_attempts` counts the first call.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    def decorator(func: F) -> F:
        if inspect.iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
                for attempt in range(1, max_attempts + 1):
                    try:
                        return await func(*args, **kwargs)
                    except retry_on as e:
                        logger.warning(
                            "[RETRY] Async function '%s' attempt %d failed: %s",
                            func.__name__,
                            attempt,
                            describe_error(e),
                        )
                        if attempt == max_attempts:
                            raise
                        await asyncio.sleep(delay * attempt * (0.5 + rng() / 2))

            return cast(F, async_wrapper)

        @wraps(func)
        def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
            for attempt in range(1, max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except retry_on as e:
                    logger.warning(
                        "[RETRY] Sync function '%s' attempt %d failed: %s",
                        func.__name__,
                        attempt,
                        describe_error(e),
                    )
                    if attempt == max_attempts:
                        raise
                    time.sleep(delay * attempt * (0.5 + rng() / 2))

        return cast(F, sync_wrapper)

    return decorator
