"""Lua scripts for the cache: each resolves every version counter of a key and touches
the value in one round trip."""

from pathlib import Path

CACHE_GET_SCRIPT = Path(__file__).with_name("cache_get.lua").read_text(encoding="utf-8")
CACHE_RESERVE_SCRIPT = (
    Path(__file__).with_name("cache_reserve.lua").read_text(encoding="utf-8")
)
CACHE_SET_SCRIPT = Path(__file__).with_name("cache_set.lua").read_text(encoding="utf-8")
CACHE_DELETE_SCRIPT = (
    Path(__file__).with_name("cache_delete.lua").read_text(encoding="utf-8")
)
CACHE_INVALIDATE_SCRIPT = (
    Path(__file__).with_name("cache_invalidate.lua").read_text(encoding="utf-8")
)
