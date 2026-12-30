from collections.abc import Iterator
from unittest.mock import AsyncMock

from fastapi import Response
import pytest

from src.core.limiter import FastAPILimiter, default_identifier
from src.core.limiter.depends import RateLimiter
from src.core.limiter.fallback import InMemoryWindows
from src.core.redis.degradation import RedisDegradationReporter
from tests.fakes.redis import InMemoryRedis
from tests.helpers.requests import build_request


async def sample_endpoint() -> None:
    return None


@pytest.fixture
def limiter_state() -> Iterator[None]:
    prev_redis = FastAPILimiter.redis
    prev_sha = FastAPILimiter.lua_sha
    prev_fallback = RateLimiter._fallback
    prev_reporter = RateLimiter._degradation_reporter
    RateLimiter._fallback = InMemoryWindows()
    RateLimiter._degradation_reporter = RedisDegradationReporter("RateLimiter")
    yield
    FastAPILimiter.redis = prev_redis
    FastAPILimiter.lua_sha = prev_sha
    RateLimiter._fallback = prev_fallback
    RateLimiter._degradation_reporter = prev_reporter


@pytest.mark.asyncio
async def test_default_identifier_ignores_forwarded_for_header() -> None:
    plain = build_request(path="/test")
    forged = build_request(
        path="/test",
        headers={"X-Forwarded-For": "9.9.9.9, 8.8.8.8"},
    )

    assert await default_identifier(plain) == await default_identifier(forged)


@pytest.mark.asyncio
async def test_default_identifier_uses_peer_address() -> None:
    request = build_request(path="/test")

    assert await default_identifier(request) == "127.0.0.1"


@pytest.mark.asyncio
async def test_unique_forwarded_for_per_request_shares_one_limit_window(
    limiter_state: None,
    fake_redis: InMemoryRedis,
) -> None:
    """A fresh XFF per request must not hand out a fresh limiter bucket."""
    FastAPILimiter.redis = fake_redis
    FastAPILimiter.lua_sha = await fake_redis.script_load(FastAPILimiter.lua_script)
    limiter = RateLimiter(times=2, seconds=60, callback=AsyncMock())
    response = Response()

    for index in range(3):
        request = build_request(
            path="/test",
            endpoint=sample_endpoint,
            headers={"X-Forwarded-For": f"203.0.113.{index}"},
        )
        await limiter(request, response)

    endpoint_name = f"{sample_endpoint.__module__}.{sample_endpoint.__qualname__}"
    assert fake_redis.evalsha_keys == [f"limiter:127.0.0.1:{endpoint_name}:2/60000"] * 3


async def other_endpoint() -> None:
    return None


@pytest.mark.asyncio
async def test_path_ids_share_one_limit_window(
    limiter_state: None,
    fake_redis: InMemoryRedis,
) -> None:
    """Keying on the concrete path gave a guest a fresh budget per id, so
    enumerating /items/{id} was never throttled."""
    FastAPILimiter.redis = fake_redis
    FastAPILimiter.lua_sha = await fake_redis.script_load(FastAPILimiter.lua_script)
    limiter = RateLimiter(times=2, seconds=60, callback=AsyncMock())
    response = Response()

    for index in range(3):
        request = build_request(path=f"/items/{index}", endpoint=sample_endpoint)
        await limiter(request, response)

    assert len(set(fake_redis.evalsha_keys)) == 1


@pytest.mark.asyncio
async def test_different_endpoints_keep_separate_limit_windows(
    limiter_state: None,
    fake_redis: InMemoryRedis,
) -> None:
    """With the path gone from the identifier, the endpoint name is what keeps
    one route from spending another route's budget."""
    FastAPILimiter.redis = fake_redis
    FastAPILimiter.lua_sha = await fake_redis.script_load(FastAPILimiter.lua_script)
    limiter = RateLimiter(times=1, seconds=60, callback=AsyncMock())
    response = Response()

    await limiter(build_request(path="/a", endpoint=sample_endpoint), response)
    await limiter(build_request(path="/b", endpoint=other_endpoint), response)

    assert len(set(fake_redis.evalsha_keys)) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:DB8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"),
        ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("203.0.113.7", "203.0.113.7"),
        ("fe80::1%en0", "fe80::/64"),
        ("not-an-address", "unknown"),
        ("2001:db8::1::", "unknown"),
    ],
)
async def test_an_ipv6_client_is_its_64_network(host: str, expected: str) -> None:
    """One subscriber owns a whole /64: counted by address, they got a fresh
    budget for every request."""
    request = build_request(path="/test")
    request.scope["client"] = (host, 1)

    assert await default_identifier(request) == expected
