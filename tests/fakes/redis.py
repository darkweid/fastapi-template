import asyncio
from collections.abc import Callable
import fnmatch
import hashlib
import json
import time
from typing import Any

import redis.exceptions as redis_exc

from src.core.auth.redis_scripts import (
    CLAIM_SEND_SLOT_SCRIPT,
    CONSUME_CHALLENGE_SCRIPT,
    GIVE_BACK_LOGIN_SLOT_SCRIPT,
    ROTATE_REFRESH_TOKEN_SCRIPT,
    TAKE_LOGIN_SLOT_SCRIPT,
)
from src.core.cache.redis_scripts import (
    CACHE_DELETE_SCRIPT,
    CACHE_GET_SCRIPT,
    CACHE_INVALIDATE_SCRIPT,
    CACHE_RESERVE_SCRIPT,
    CACHE_SET_SCRIPT,
)
from taskiq_worker.receiver import RELEASE_CLAIM_SCRIPT, RENEW_CLAIM_SCRIPT


def _normalize_key(key: str | bytes) -> str:
    if isinstance(key, bytes):
        return key.decode("utf-8")
    return key


def _normalize_value(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


def _now() -> float:
    return time.monotonic()


async def _round_trip() -> None:
    """Yield the way a real command does, so concurrent callers interleave.

    Without this every method here runs start to finish before the event loop
    looks at anyone else, and a race test passes against an implementation that
    reads and writes in two round trips - which is the bug those tests exist to
    catch. Script bodies must not call this: Redis runs a script as one unit.
    """
    await asyncio.sleep(0)


class InMemoryTransaction:
    """MULTI/EXEC: queues commands, then applies all of them or none."""

    def __init__(self, redis: InMemoryRedis) -> None:
        self._redis = redis
        self._commands: list[Callable[[], Any]] = []

    async def __aenter__(self) -> InMemoryTransaction:
        return self

    async def __aexit__(self, *_: object) -> None:
        self._commands = []

    def delete(self, *keys: str | bytes) -> InMemoryTransaction:
        self._commands.append(
            lambda: sum(self._redis._drop(_normalize_key(key)) for key in keys)
        )
        return self

    def zrem(self, key: str | bytes, *members: str | bytes) -> InMemoryTransaction:
        self._commands.append(lambda: self._redis._zrem(key, *members))
        return self

    def incr(self, key: str | bytes) -> InMemoryTransaction:
        self._commands.append(lambda: self._redis._incr(key))
        return self

    def expire(self, key: str | bytes, seconds: int) -> InMemoryTransaction:
        self._commands.append(lambda: self._redis._expire(_normalize_key(key), seconds))
        return self

    async def execute(self) -> list[Any]:
        await _round_trip()
        if self._redis._failures > 0:
            self._redis._failures -= 1
            raise self._redis._failure_error
        commands, self._commands = self._commands, []
        return [command() for command in commands]


class InMemoryRedis:
    def __init__(self) -> None:
        # Wall clock behind TIME/time(): tests pin it to a fixed value so the
        # refresh grace-window math never races the real clock. Key expiry
        # stays on time.monotonic() and is unaffected by reassigning this.
        self.wall_clock: Callable[[], float] = time.time
        # Last generation a cache reservation started. The wall clock is often pinned
        # in tests, and two reservations reading the same pinned TIME would reuse a
        # generation real Redis - whose clock moves between scripts - never does.
        self._last_cache_generation = 0
        self._store: dict[str, str] = {}
        self._zsets: dict[str, dict[str, float]] = {}
        self._expires: dict[str, float] = {}
        self._scripts: dict[str, str] = {}
        self._evalsha_overrides: dict[str, int] = {}
        # Keys every evalsha ran against, in order. The rate limiter is the only
        # evalsha user, so this doubles as a record of which limiter windows a
        # request actually consumed.
        self.evalsha_keys: list[str] = []
        self.closed = False
        self.cache_eval_calls = 0
        self._failures = 0
        self._failure_error: Exception = redis_exc.ConnectionError("fake redis down")
        # A full instance under noeviction. Real Redis refuses only commands that
        # may grow memory, so only the SETs of the cache reserve and set scripts
        # are refused: reads, DEL and EXPIRE keep working, and a fake refusing them
        # too would hide code that treats a successful read as proof the instance
        # recovered.
        self.out_of_memory = False

    def set_evalsha_result(self, key: str, result: int) -> None:
        self._evalsha_overrides[key] = result

    def clear_evalsha_overrides(self) -> None:
        self._evalsha_overrides.clear()

    def fail_next_commands(
        self, count: int = 1, *, error: Exception | None = None
    ) -> None:
        self._failures = count
        self._failure_error = error or redis_exc.ConnectionError("fake redis down")

    def _purge_expired(self, key: str) -> None:
        expires_at = self._expires.get(key)
        if expires_at is None:
            return
        if _now() >= expires_at:
            self._store.pop(key, None)
            self._zsets.pop(key, None)
            self._expires.pop(key, None)

    def _read(self, key: str) -> str | None:
        """The store as a script sees it: no yield, no round trip."""
        self._purge_expired(key)
        return self._store.get(key)

    def _write(self, key: str, value: str, *, ttl_seconds: int | None = None) -> None:
        self._store[key] = value
        if ttl_seconds is not None:
            self._expires[key] = _now() + int(ttl_seconds)

    def _drop(self, key: str) -> int:
        self._purge_expired(key)
        if key not in self._store and key not in self._zsets:
            return 0
        self._store.pop(key, None)
        self._zsets.pop(key, None)
        self._expires.pop(key, None)
        return 1

    def _expire(self, key: str, seconds: int) -> None:
        if key in self._store or key in self._zsets:
            self._expires[key] = _now() + int(seconds)

    async def get(self, key: str | bytes) -> str | None:
        await _round_trip()
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        return self._store.get(key_norm)

    async def set(
        self,
        key: str | bytes,
        value: Any,
        *,
        ex: int | None = None,
        px: int | None = None,
        nx: bool = False,
    ) -> bool:
        await _round_trip()
        key_norm = _normalize_key(key)
        if nx:
            self._purge_expired(key_norm)
            if key_norm in self._store:
                return False
        self._store[key_norm] = _normalize_value(value)
        if ex is not None:
            self._expires[key_norm] = _now() + int(ex)
        elif px is not None:
            self._expires[key_norm] = _now() + (int(px) / 1000)
        else:
            self._expires.pop(key_norm, None)
        return True

    async def setex(self, key: str | bytes, time_seconds: int, value: Any) -> bool:
        await _round_trip()
        return await self.set(key, value, ex=time_seconds)

    async def delete(self, *keys: str | bytes) -> int:
        await _round_trip()
        deleted = 0
        for key in keys:
            key_norm = _normalize_key(key)
            self._purge_expired(key_norm)
            if key_norm in self._store or key_norm in self._zsets:
                self._store.pop(key_norm, None)
                self._zsets.pop(key_norm, None)
                self._expires.pop(key_norm, None)
                deleted += 1
        return deleted

    async def exists(self, *keys: str | bytes) -> int:
        """How many of the keys exist, a repeated key counted each time - as Redis does."""
        await _round_trip()
        present = 0
        for key in keys:
            key_norm = _normalize_key(key)
            self._purge_expired(key_norm)
            present += int(key_norm in self._store or key_norm in self._zsets)
        return present

    async def expire(self, key: str | bytes, seconds: int, *, nx: bool = False) -> bool:
        await _round_trip()
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        if key_norm not in self._store and key_norm not in self._zsets:
            return False
        if nx and key_norm in self._expires:
            return False
        self._expires[key_norm] = _now() + int(seconds)
        return True

    async def incr(self, key: str | bytes) -> int:
        await _round_trip()
        return self._incr(key)

    def _incr(self, key: str | bytes) -> int:
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        # Writes the store directly: set() would drop the TTL, but Redis INCR
        # preserves it.
        value = int(self._store.get(key_norm, "0")) + 1
        self._store[key_norm] = str(value)
        return value

    async def zadd(self, key: str | bytes, mapping: dict[str, float]) -> int:
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        target = self._zsets.setdefault(key_norm, {})
        added = 0
        for member, score in mapping.items():
            member_norm = _normalize_value(member)
            if member_norm not in target:
                added += 1
            target[member_norm] = float(score)
        return added

    async def zrem(self, key: str | bytes, *members: str | bytes) -> int:
        return self._zrem(key, *members)

    def _zrem(self, key: str | bytes, *members: str | bytes) -> int:
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        target = self._zsets.get(key_norm)
        if target is None:
            return 0
        removed = 0
        for member in members:
            member_norm = _normalize_value(member)
            if member_norm in target:
                target.pop(member_norm)
                removed += 1
        if not target:
            self._zsets.pop(key_norm, None)
            self._expires.pop(key_norm, None)
        return removed

    def pipeline(self, transaction: bool = True) -> InMemoryTransaction:
        if not transaction:
            raise NotImplementedError("Only MULTI/EXEC is supported in fake Redis.")
        return InMemoryTransaction(self)

    async def zrange(self, key: str | bytes, start: int, end: int) -> list[str]:
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        members = [
            member
            for member, _score in sorted(
                self._zsets.get(key_norm, {}).items(),
                key=lambda item: (item[1], item[0]),
            )
        ]
        # Redis treats `end` as inclusive, with -1 meaning the last member.
        return members[start : end + 1 if end != -1 else None]

    async def zremrangebyscore(
        self, key: str | bytes, min_score: float, max_score: float
    ) -> int:
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        target = self._zsets.get(key_norm)
        if target is None:
            return 0
        doomed = [
            member
            for member, score in target.items()
            if float(min_score) <= score <= float(max_score)
        ]
        for member in doomed:
            target.pop(member)
        if not target:
            self._zsets.pop(key_norm, None)
            self._expires.pop(key_norm, None)
        return len(doomed)

    async def zscore(self, key: str | bytes, member: str) -> float | None:
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        return self._zsets.get(key_norm, {}).get(_normalize_value(member))

    async def ttl(self, key: str | bytes) -> int:
        await _round_trip()
        key_norm = _normalize_key(key)
        self._purge_expired(key_norm)
        if key_norm not in self._store and key_norm not in self._zsets:
            return -2
        expires_at = self._expires.get(key_norm)
        if expires_at is None:
            return -1
        # round(), not int(): truncation would report one second short whenever
        # a fraction of a millisecond elapses between set() and this call.
        return max(0, round(expires_at - _now()))

    async def scan(
        self,
        cursor: int = 0,
        match: str | None = None,
        count: int | None = None,
    ) -> tuple[int, list[str]]:
        for key in list(self._store.keys()):
            self._purge_expired(key)

        keys = list(self._store.keys())
        if match:
            keys = [key for key in keys if fnmatch.fnmatch(key, match)]
        if count is not None:
            keys = keys[:count]
        return 0, keys

    async def script_load(self, script: str) -> str:
        sha = hashlib.sha1(script.encode("utf-8")).hexdigest()
        self._scripts[sha] = script
        return sha

    async def evalsha(
        self,
        sha: str,
        numkeys: int,
        *keys_and_args: Any,
    ) -> int:
        if sha not in self._scripts:
            raise redis_exc.NoScriptError(
                "NOSCRIPT No matching script. Please use EVAL."
            )

        keys = [_normalize_key(key) for key in keys_and_args[:numkeys]]
        key = keys[0] if keys else ""
        self.evalsha_keys.append(key)
        if key in self._evalsha_overrides:
            return self._evalsha_overrides[key]
        return 0

    async def eval(
        self,
        script: str,
        numkeys: int,
        *keys_and_args: Any,
    ) -> Any:
        if self._failures > 0:
            self._failures -= 1
            raise self._failure_error

        normalized = script.strip()
        if normalized == ROTATE_REFRESH_TOKEN_SCRIPT.strip():
            return self._eval_rotate_refresh_token(numkeys, *keys_and_args)
        if normalized == CONSUME_CHALLENGE_SCRIPT.strip():
            return self._eval_consume_challenge(numkeys, *keys_and_args)
        if normalized == TAKE_LOGIN_SLOT_SCRIPT.strip():
            return self._eval_take_login_slot(*keys_and_args)
        if normalized == GIVE_BACK_LOGIN_SLOT_SCRIPT.strip():
            key = _normalize_key(keys_and_args[0])
            taken = int(self._read(key) or 0)
            if taken > 0:
                self._write(key, str(taken - 1))
            return 0
        if normalized == CLAIM_SEND_SLOT_SCRIPT.strip():
            return self._eval_claim_send_slot(*keys_and_args)
        if normalized == RELEASE_CLAIM_SCRIPT.strip():
            key = _normalize_key(keys_and_args[0])
            if self._read(key) != _normalize_value(keys_and_args[1]):
                return 0
            return self._drop(key)
        if normalized == RENEW_CLAIM_SCRIPT.strip():
            key = _normalize_key(keys_and_args[0])
            token = _normalize_value(keys_and_args[1])
            if self._read(key) not in (None, token):
                return 0
            self._write(key, token)
            self._expire(key, int(keys_and_args[2]))
            return 1

        # The cache scripts take a variable number of key arguments - one version
        # counter for the namespace plus one per tag - so the split follows numkeys
        # exactly as Redis does, not a fixed position.
        counters = [_normalize_key(key) for key in keys_and_args[:numkeys]]
        args = keys_and_args[numkeys:]
        if normalized == CACHE_GET_SCRIPT.strip():
            return self._eval_cache_get(counters, *args)
        if normalized == CACHE_RESERVE_SCRIPT.strip():
            return self._eval_cache_reserve(counters, *args)
        if normalized == CACHE_SET_SCRIPT.strip():
            return self._eval_cache_set(counters, *args)
        if normalized == CACHE_DELETE_SCRIPT.strip():
            return self._eval_cache_delete(counters, *args)
        if normalized == CACHE_INVALIDATE_SCRIPT.strip():
            return self._eval_cache_invalidate(counters, *args)
        raise NotImplementedError("Script not supported in fake Redis.")

    # Every script body below is synchronous, and a new one must be too: an
    # await between the read that decides and the write that acts would let two
    # callers interleave where real Redis - which runs a script as one unit -
    # cannot. A race test would then pass against an implementation that does
    # not hold, and a cache test would see a version counter Redis can never
    # produce. They reach the store through _read/_write/_drop/_expire for the
    # same reason: the public commands yield.
    def _cache_versions(self, counters: list[str]) -> list[str] | None:
        versions: list[str] = []
        for counter in counters:
            version = self._read(counter)
            if version is None:
                return None
            versions.append(version)
        return versions

    @staticmethod
    def _cache_value_key(versions: list[str], prefix_ns: str, suffix: str) -> str:
        return f"{prefix_ns}:v{'.'.join(versions)}:{suffix}"

    def _next_cache_generation(self) -> str:
        microseconds = int(self.wall_clock() * 1_000_000)
        self._last_cache_generation = max(microseconds, self._last_cache_generation + 1)
        seconds, usec = divmod(self._last_cache_generation, 1_000_000)
        return f"{seconds}{usec:06d}"

    def _eval_cache_get(self, counters: list[str], *args: Any) -> str | None:
        self.cache_eval_calls += 1
        versions = self._cache_versions(counters)
        if versions is None:
            return None
        key = self._cache_value_key(
            versions, _normalize_value(args[0]), _normalize_value(args[1])
        )
        return self._read(key)

    def _refuse_write_when_full(self) -> None:
        if self.out_of_memory:
            raise redis_exc.OutOfMemoryError(
                "command not allowed when used memory > 'maxmemory'."
            )

    def _eval_cache_reserve(self, counters: list[str], *args: Any) -> list[str]:
        self.cache_eval_calls += 1
        generation = self._next_cache_generation()
        versions: list[str] = []
        for counter in counters:
            version = self._read(counter)
            if version is None:
                self._refuse_write_when_full()
                version = generation
                self._write(counter, version, ttl_seconds=int(args[0]))
            versions.append(version)
        for counter in counters:
            if self._expires[counter] - _now() < int(args[0]):
                self._expire(counter, int(args[0]))
        return versions

    def _eval_cache_set(self, counters: list[str], *args: Any) -> int:
        self.cache_eval_calls += 1
        reserved = [_normalize_value(version) for version in args[4:]]
        if self._cache_versions(counters) != reserved:
            return 0
        self._refuse_write_when_full()
        key = self._cache_value_key(
            reserved, _normalize_value(args[0]), _normalize_value(args[1])
        )
        self._write(key, _normalize_value(args[2]), ttl_seconds=int(args[3]))
        for counter in counters:
            if self._expires[counter] < _now() + int(args[3]):
                self._expire(counter, int(args[3]))
        return 1

    def _eval_cache_delete(self, counters: list[str], *args: Any) -> int:
        versions = self._cache_versions(counters)
        if versions is None:
            return 0
        key = self._cache_value_key(
            versions, _normalize_value(args[0]), _normalize_value(args[1])
        )
        return self._drop(key)

    def _eval_cache_invalidate(self, counters: list[str], *args: Any) -> int:
        return sum(self._drop(counter) for counter in counters)

    def _eval_take_login_slot(self, key: str, limit: str, window: str) -> int:
        taken = int(self._read(key) or 0)
        admitted = taken < int(limit)
        if admitted:
            self._write(key, str(taken + 1))
        if key not in self._expires:
            self._expire(key, int(window))
        return 0 if admitted else max(round(self._expires[key] - _now()), 1)

    def _eval_claim_send_slot(
        self,
        key: str,
        owner: str,
        interval: str,
        busy_interval: str,
        busy_after: str,
        day: str,
    ) -> int:
        now_ms = int(self.wall_clock() * 1000)
        self._purge_expired(key)
        sends = {
            member: score
            for member, score in self._zsets.get(key, {}).items()
            if score > now_ms - int(day) * 1000
        }
        if sends:
            wait = busy_interval if len(sends) >= int(busy_after) else interval
            if now_ms - max(sends.values()) < int(wait) * 1000:
                return 0
        self._zsets[key] = {**sends, owner: float(now_ms)}
        self._expire(key, int(day))
        return 1

    def _eval_consume_challenge(self, numkeys: int, *keys_and_args: Any) -> str:
        if numkeys not in (1, 2):
            raise ValueError("CONSUME_CHALLENGE_SCRIPT expects 1 or 2 keys.")

        keys = [_normalize_key(key) for key in keys_and_args[:numkeys]]
        challenge_key = keys[0]
        presented_value = _normalize_value(keys_and_args[numkeys])

        self._purge_expired(challenge_key)
        if self._store.get(challenge_key) != presented_value:
            return "INVALID"

        for key in keys:
            self._store.pop(key, None)
            self._zsets.pop(key, None)
            self._expires.pop(key, None)
        return "OK"

    def _eval_rotate_refresh_token(
        self,
        numkeys: int,
        *keys_and_args: Any,
    ) -> str | list[str]:
        if numkeys != 5:
            raise ValueError("ROTATE_REFRESH_TOKEN_SCRIPT expects 5 keys.")

        refresh_key, used_key, access_key, sessions_key, latest_access_key = (
            _normalize_key(key) for key in keys_and_args[:5]
        )
        expected_jti = _normalize_value(keys_and_args[5])
        grace_seconds = int(keys_and_args[6])
        session_id = _normalize_value(keys_and_args[7])
        new_refresh_jti = _normalize_value(keys_and_args[8])
        refresh_ttl_seconds = int(keys_and_args[9])
        new_access_jti = _normalize_value(keys_and_args[10])
        access_ttl_seconds = int(keys_and_args[11])
        new_refresh_expires_at = int(keys_and_args[12])
        new_access_expires_at = int(keys_and_args[13])
        new_issued_at = int(keys_and_args[14])

        now = int(self.wall_clock())

        live_jti = self._read(refresh_key)
        if live_jti is None:
            return "INVALID"
        if live_jti != expected_jti:
            marker = self._read(used_key)
            if marker is not None:
                try:
                    used = json.loads(marker)
                except ValueError:
                    used = None
                if isinstance(used, dict) and used.get("refresh_jti") == live_jti:
                    try:
                        used_at = int(used["at"])
                    except (KeyError, TypeError, ValueError):
                        return "REUSED"
                    if now - used_at <= grace_seconds:
                        return ["REPLAY", marker]
            return "REUSED"

        if grace_seconds > 0:
            self._write(
                used_key,
                json.dumps(
                    {
                        "at": now,
                        "refresh_jti": new_refresh_jti,
                        "refresh_expires_at": new_refresh_expires_at,
                        "access_jti": new_access_jti,
                        "access_expires_at": new_access_expires_at,
                        "issued_at": new_issued_at,
                    }
                ),
                ttl_seconds=grace_seconds,
            )
        self._write(refresh_key, new_refresh_jti, ttl_seconds=refresh_ttl_seconds)
        self._write(access_key, new_access_jti, ttl_seconds=access_ttl_seconds)
        self._write(latest_access_key, new_access_jti, ttl_seconds=refresh_ttl_seconds)

        self._purge_expired(sessions_key)
        index = self._zsets.setdefault(sessions_key, {})
        for member in [member for member, score in index.items() if score <= now]:
            index.pop(member)
        index[session_id] = float(now + refresh_ttl_seconds)
        self._expire(sessions_key, refresh_ttl_seconds)
        return "OK"

    async def info(self, section: str | None = None) -> dict[str, int]:
        """No memory cap, like a Redis started without `maxmemory`."""
        return {"used_memory": 0, "maxmemory": 0}

    async def time(self) -> tuple[int, int]:
        now = self.wall_clock()
        return int(now), int((now % 1) * 1_000_000)

    async def ping(self) -> bool:
        return True

    def keys_snapshot(self) -> list[str]:
        """All keys currently held, string and sorted-set alike.

        For tests asserting a value never leaked into a key, not a Redis API.
        """
        return list({*self._store.keys(), *self._zsets.keys()})

    async def aclose(self) -> None:
        self.closed = True
