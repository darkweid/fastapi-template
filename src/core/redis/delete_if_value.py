from collections.abc import Awaitable
from pathlib import Path
from typing import cast

from redis.asyncio import Redis

DELETE_IF_VALUE_SCRIPT = (
    Path(__file__).with_name("delete_if_value.lua").read_text(encoding="utf-8")
)


async def delete_if_value(
    key: str, value: str, redis_client: Redis, *, also_delete: str | None = None
) -> bool:
    """Delete the key, and `also_delete` with it, only while it holds `value`."""
    keys = [key] if also_delete is None else [key, also_delete]
    verdict = await cast(
        Awaitable[str],
        redis_client.eval(
            DELETE_IF_VALUE_SCRIPT,
            len(keys),
            *keys,
            value,
        ),
    )
    return verdict == "OK"
