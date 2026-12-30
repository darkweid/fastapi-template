from collections.abc import Iterator
import logging
import traceback
from unittest.mock import AsyncMock, Mock

from fastapi import Request, Response
import pytest
import redis.exceptions as redis_exc

import src.core.limiter as limiter_module
from src.core.limiter import FastAPILimiter, default_identifier
import src.core.limiter.depends as limiter_depends
from src.core.limiter.depends import RateLimiter
from src.core.redis.degradation import (
    DEFAULT_RECOVERY_QUIET_MS,
    RedisDegradationReporter,
)
from tests.fakes.redis import InMemoryRedis
from tests.helpers.logs import capture_logger
from tests.helpers.requests import build_request


async def sample_endpoint() -> None:
    return None


async def header_identifier(request: Request) -> str:
    return request.headers["X-Rate-Key"]


class ErrorRedis:
    async def evalsha(self, *_args: object, **_kwargs: object) -> int:
        raise redis_exc.ConnectionError("down")


@pytest.fixture
def limiter_state() -> Iterator[None]:
    prev_redis = FastAPILimiter.redis
    prev_sha = FastAPILimiter.lua_sha
    prev_windows = RateLimiter._fallback_windows.copy()
    prev_reporter = RateLimiter._degradation_reporter
    RateLimiter._fallback_windows = {}
    RateLimiter._degradation_reporter = RedisDegradationReporter("RateLimiter")
    yield
    FastAPILimiter.redis = prev_redis
    FastAPILimiter.lua_sha = prev_sha
    RateLimiter._fallback_windows = prev_windows
    RateLimiter._degradation_reporter = prev_reporter


@pytest.mark.parametrize(
    "arguments",
    [
        {"times": 1},
        {"times": 0, "seconds": 1},
        {"times": -1, "seconds": 1},
        {"times": 1, "minutes": 1, "seconds": -30},
    ],
    ids=["no window", "no calls", "negative calls", "negative part"],
)
def test_rate_limiter_refuses_a_limit_that_means_nothing(
    arguments: dict[str, int],
) -> None:
    """`times=0` admitted one call per window, where it reads as none."""
    with pytest.raises(ValueError, match="Rate limiter"):
        RateLimiter(**arguments)


@pytest.mark.asyncio
async def test_rate_limiter_raises_when_not_initialized(
    limiter_state: None,
) -> None:
    FastAPILimiter.redis = None
    FastAPILimiter.lua_sha = None
    limiter = RateLimiter(times=1, seconds=1)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()

    with pytest.raises(RuntimeError, match="FastAPILimiter must be initialized"):
        await limiter(request, response)


@pytest.mark.asyncio
async def test_rate_limiter_allows_request_when_under_limit(
    limiter_state: None,
    fake_redis: InMemoryRedis,
) -> None:
    FastAPILimiter.redis = fake_redis
    FastAPILimiter.lua_sha = await fake_redis.script_load(FastAPILimiter.lua_script)
    callback = AsyncMock()
    limiter = RateLimiter(times=1, seconds=1, callback=callback)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()

    await limiter(request, response)

    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_limiter_calls_callback_on_limit(
    limiter_state: None,
    fake_redis: InMemoryRedis,
) -> None:
    FastAPILimiter.redis = fake_redis
    FastAPILimiter.lua_sha = await fake_redis.script_load(FastAPILimiter.lua_script)
    callback = AsyncMock()
    limiter = RateLimiter(times=1, seconds=1, callback=callback)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()

    rate_key = await default_identifier(request)
    key = (
        f"{FastAPILimiter.prefix}:{rate_key}:"
        f"{sample_endpoint.__module__}.{sample_endpoint.__qualname__}:1/1000"
    )
    fake_redis.set_evalsha_result(key, 1000)

    await limiter(request, response)

    callback.assert_awaited_once_with(request, response, 1000)


@pytest.mark.asyncio
async def test_rate_limiter_key_qualifies_endpoint_by_module(
    limiter_state: None,
    fake_redis: InMemoryRedis,
) -> None:
    # Two modules can both expose an endpoint named `create` - a bare __name__
    # would silently merge their buckets into one shared limit.
    FastAPILimiter.redis = fake_redis
    FastAPILimiter.lua_sha = await fake_redis.script_load(FastAPILimiter.lua_script)
    limiter = RateLimiter(times=1, seconds=1, callback=AsyncMock())
    request = build_request(path="/test", endpoint=sample_endpoint)

    await limiter(request, Response())

    rate_key = await default_identifier(request)
    expected_key = (
        f"{FastAPILimiter.prefix}:{rate_key}:"
        f"{sample_endpoint.__module__}.{sample_endpoint.__qualname__}:1/1000"
    )
    assert fake_redis.evalsha_keys[-1] == expected_key


@pytest.mark.asyncio
async def test_rate_limiter_loads_script_when_missing(
    limiter_state: None,
    fake_redis: InMemoryRedis,
) -> None:
    FastAPILimiter.redis = fake_redis
    FastAPILimiter.lua_sha = "missing"
    callback = AsyncMock()
    limiter = RateLimiter(times=1, seconds=1, callback=callback)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()

    await limiter(request, response)

    assert FastAPILimiter.lua_sha in fake_redis._scripts
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_limiter_uses_in_memory_fallback_on_redis_error(
    limiter_state: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FastAPILimiter.redis = ErrorRedis()
    FastAPILimiter.lua_sha = "sha"
    callback = AsyncMock()
    limiter = RateLimiter(times=1, seconds=1, callback=callback)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()

    current_time_ms = 1_000
    monkeypatch.setattr(
        limiter_depends,
        "_current_time_ms",
        lambda: current_time_ms,
    )

    await limiter(request, response)
    callback.assert_not_awaited()

    await limiter(request, response)
    callback.assert_awaited_once_with(request, response, 1000)


@pytest.mark.asyncio
async def test_rate_limiter_fallback_window_resets_after_expiry(
    limiter_state: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FastAPILimiter.redis = ErrorRedis()
    FastAPILimiter.lua_sha = "sha"
    callback = AsyncMock()
    limiter = RateLimiter(times=1, seconds=1, callback=callback)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()

    current_time_ms = 1_000

    def fake_now_ms() -> int:
        return current_time_ms

    monkeypatch.setattr(limiter_depends, "_current_time_ms", fake_now_ms)

    await limiter(request, response)
    current_time_ms = 2_001
    await limiter(request, response)

    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_limiter_fallback_evicts_oldest_window_when_capacity_reached(
    limiter_state: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FastAPILimiter.redis = ErrorRedis()
    FastAPILimiter.lua_sha = "sha"
    callback = AsyncMock()
    warning_mock = Mock()
    limiter = RateLimiter(
        times=1,
        seconds=1,
        callback=callback,
        identifier=header_identifier,
    )

    current_time_ms = 1_000

    def fake_now_ms() -> int:
        return current_time_ms

    monkeypatch.setattr(limiter_depends, "_current_time_ms", fake_now_ms)
    monkeypatch.setattr(RateLimiter, "_fallback_max_entries", 2)
    monkeypatch.setattr(limiter_depends.logger, "warning", warning_mock)

    first_request = build_request(
        path="/test",
        endpoint=sample_endpoint,
        headers={"X-Rate-Key": "alpha"},
    )
    second_request = build_request(
        path="/test",
        endpoint=sample_endpoint,
        headers={"X-Rate-Key": "beta"},
    )
    third_request = build_request(
        path="/test",
        endpoint=sample_endpoint,
        headers={"X-Rate-Key": "gamma"},
    )
    response = Response()

    await limiter(first_request, response)
    current_time_ms += 1
    await limiter(second_request, response)
    current_time_ms += 1
    await limiter(third_request, response)

    assert len(RateLimiter._fallback_windows) == 2
    fallback_keys = set(RateLimiter._fallback_windows)
    endpoint_name = f"{sample_endpoint.__module__}.{sample_endpoint.__qualname__}"
    assert f"limiter:alpha:{endpoint_name}:1/1000" not in fallback_keys
    assert f"limiter:beta:{endpoint_name}:1/1000" in fallback_keys
    assert f"limiter:gamma:{endpoint_name}:1/1000" in fallback_keys
    warning_mock.assert_called_once()
    assert "In-memory fallback capacity reached" in warning_mock.call_args.args[0]
    callback.assert_not_awaited()


@pytest.mark.asyncio
async def test_rate_limiter_allows_request_when_fallback_itself_fails(
    limiter_state: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FastAPILimiter.redis = ErrorRedis()
    FastAPILimiter.lua_sha = "sha"
    callback = AsyncMock()
    limiter = RateLimiter(times=1, seconds=1, callback=callback)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()
    fallback_error = RuntimeError("memory limiter broken")
    error_mock = Mock()

    monkeypatch.setattr(
        limiter,
        "_check_limit_in_memory",
        Mock(side_effect=fallback_error),
    )
    monkeypatch.setattr(limiter_depends.logger, "error", error_mock)

    await limiter(request, response)

    callback.assert_not_awaited()
    assert error_mock.call_count == 2
    assert "security-significant incident" in error_mock.call_args_list[1].args[0]


@pytest.mark.asyncio
async def test_rate_limiter_reports_sentry_on_fallback_activation_with_cooldown(
    limiter_state: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FastAPILimiter.redis = ErrorRedis()
    FastAPILimiter.lua_sha = "sha"
    callback = AsyncMock()
    capture_message_mock = Mock()
    limiter = RateLimiter(times=10, seconds=1, callback=callback)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()

    current_time_ms = 1_000

    def fake_now_ms() -> int:
        return current_time_ms

    monkeypatch.setattr(limiter_depends, "_current_time_ms", fake_now_ms)
    RateLimiter._degradation_reporter = RedisDegradationReporter(
        "RateLimiter", clock=fake_now_ms
    )
    monkeypatch.setattr(
        "src.core.redis.degradation.sentry_sdk.capture_message",
        capture_message_mock,
    )

    await limiter(request, response)
    await limiter(request, response)
    current_time_ms += RateLimiter._degradation_reporter._cooldown_ms + 1
    await limiter(request, response)

    callback.assert_not_awaited()
    assert capture_message_mock.call_count == 2
    first_call = capture_message_mock.call_args_list[0]
    second_call = capture_message_mock.call_args_list[1]
    assert "[RateLimiter] Redis is degraded" in first_call.args[0]
    assert first_call.kwargs["level"] == "error"
    assert "[RateLimiter] Redis is degraded" in second_call.args[0]


@pytest.mark.asyncio
async def test_rate_limiter_reports_sentry_on_redis_recovery(
    limiter_state: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    FastAPILimiter.redis = object()
    FastAPILimiter.lua_sha = "sha"
    callback = AsyncMock()
    capture_message_mock = Mock()
    limiter = RateLimiter(times=2, seconds=1, callback=callback)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()

    current_time_ms = 1_000

    def fake_now_ms() -> int:
        return current_time_ms

    monkeypatch.setattr(limiter_depends, "_current_time_ms", fake_now_ms)
    RateLimiter._degradation_reporter = RedisDegradationReporter(
        "RateLimiter", clock=fake_now_ms
    )
    monkeypatch.setattr(
        "src.core.redis.degradation.sentry_sdk.capture_message",
        capture_message_mock,
    )
    eval_redis_limit_mock = AsyncMock(
        side_effect=[
            redis_exc.ConnectionError("down"),
            redis_exc.ConnectionError("down"),
            0,
        ]
    )
    monkeypatch.setattr(limiter, "_eval_redis_limit", eval_redis_limit_mock)

    await limiter(request, response)
    current_time_ms = 1_500
    await limiter(request, response)
    current_time_ms = 1_500 + DEFAULT_RECOVERY_QUIET_MS
    await limiter(request, response)

    callback.assert_not_awaited()
    assert capture_message_mock.call_count == 2
    assert (
        "[RateLimiter] Redis is degraded"
        in capture_message_mock.call_args_list[0].args[0]
    )
    assert capture_message_mock.call_args_list[0].kwargs["level"] == "error"
    assert (
        "[RateLimiter] Redis recovered"
        in capture_message_mock.call_args_list[1].args[0]
    )
    assert capture_message_mock.call_args_list[1].kwargs["contexts"] == {
        "redis_degradation": {
            "failure_count": 2,
            "first_failure_ms_ago": 60_500,
            "last_failure_ms_ago": 60_000,
        }
    }
    assert capture_message_mock.call_args_list[1].kwargs["level"] == "info"


@pytest.mark.asyncio
async def test_rate_limiter_does_not_report_recovery_on_a_refused_call(
    limiter_state: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A refused call only reads, which an out-of-memory Redis still answers;
    counting it as recovery would file a recovery and a fresh degradation for
    every refused request while the outage lasts."""
    FastAPILimiter.redis = object()
    FastAPILimiter.lua_sha = "sha"
    callback = AsyncMock()
    capture_message_mock = Mock()
    limiter = RateLimiter(times=1, seconds=1, callback=callback)
    request = build_request(path="/test", endpoint=sample_endpoint)
    response = Response()
    now_ms = [0]
    RateLimiter._degradation_reporter = RedisDegradationReporter(
        "RateLimiter", clock=lambda: now_ms[0]
    )
    monkeypatch.setattr(
        "src.core.redis.degradation.sentry_sdk.capture_message",
        capture_message_mock,
    )
    out_of_memory = redis_exc.OutOfMemoryError("command not allowed when OOM")
    monkeypatch.setattr(
        limiter,
        "_eval_redis_limit",
        AsyncMock(side_effect=[out_of_memory, 750, 0]),
    )

    await limiter(request, response)
    now_ms[0] = DEFAULT_RECOVERY_QUIET_MS
    await limiter(request, response)

    assert capture_message_mock.call_count == 1
    assert "Redis is degraded" in capture_message_mock.call_args.args[0]

    await limiter(request, response)

    assert capture_message_mock.call_count == 2
    assert "Redis recovered" in capture_message_mock.call_args.args[0]


@pytest.mark.asyncio
async def test_a_limiter_logs_no_key(
    limiter_state: None,
    fake_redis: InMemoryRedis,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The key holds the caller's IP or user id, or whatever a custom identifier
    returned, and a Redis error can quote the command it stood in."""
    request = build_request(
        path="/test",
        endpoint=sample_endpoint,
        headers={"X-Rate-Key": "secret@example.com"},
    )
    refusing = RateLimiter(
        times=1, seconds=1, identifier=header_identifier, callback=AsyncMock()
    )

    with capture_logger(caplog, limiter_depends.logger):
        FastAPILimiter.redis = fake_redis
        FastAPILimiter.lua_sha = "sha"
        with monkeypatch.context() as patched:
            patched.setattr(refusing, "_check_limit", AsyncMock(return_value=1000))
            await refusing(request, Response())

        FastAPILimiter.redis = ErrorRedis()
        FastAPILimiter.lua_sha = "sha"
        await refusing(request, Response())
        monkeypatch.setattr(
            refusing,
            "_check_limit_in_memory",
            Mock(side_effect=redis_exc.ResponseError("SET secret@example.com")),
        )
        await refusing(request, Response())

    assert "Limit exceeded on" in caplog.text
    assert "Redis unavailable: ConnectionError" in caplog.text
    assert "security-significant incident" in caplog.text
    assert "secret@example.com" not in caplog.text
    [refusal] = [r for r in caplog.records if "Limit exceeded" in r.getMessage()]
    assert refusal.levelno == logging.INFO


async def test_a_failed_start_keeps_the_text_of_the_redis_error_out(
    limiter_state: None, caplog: pytest.LogCaptureFixture
) -> None:
    client = AsyncMock()
    client.script_load.side_effect = redis_exc.ResponseError("unknown 'SET s3cr3t'")

    with capture_logger(caplog, limiter_module.logger):
        with pytest.raises(RuntimeError, match="script: ResponseError$") as caught:
            await FastAPILimiter.init(client)

    assert "s3cr3t" not in "".join(traceback.format_exception(caught.value))
    assert "s3cr3t" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("redis_down", [False, True], ids=["redis", "fallback"])
async def test_two_limits_on_one_route_count_apart(
    limiter_state: None, fake_redis: InMemoryRedis, redis_down: bool
) -> None:
    """Sharing a counter, each request counted twice and the short window's end
    reset the long one."""
    FastAPILimiter.redis = ErrorRedis() if redis_down else fake_redis
    FastAPILimiter.lua_sha = await fake_redis.script_load(FastAPILimiter.lua_script)
    request = build_request(path="/test", endpoint=sample_endpoint)
    callback = AsyncMock()
    burst = RateLimiter(times=2, seconds=1, callback=callback)
    hourly = RateLimiter(times=2, hours=1, callback=callback)

    for _ in range(2):
        await burst(request, Response())
        await hourly(request, Response())

    callback.assert_not_awaited()
    if not redis_down:
        assert len(set(fake_redis.evalsha_keys)) == 2
