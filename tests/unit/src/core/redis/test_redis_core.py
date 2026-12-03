from unittest.mock import AsyncMock

from redis.exceptions import ConnectionError

from src.core.redis.core import create_redis_client


def test_a_client_decodes_responses() -> None:
    """Every auth comparison - Lua verdicts, stored jti values - is a string
    comparison, and each one is wrong against bytes."""
    client = create_redis_client("redis://localhost:6379/0")

    assert client.connection_pool.connection_kwargs["decode_responses"] is True


async def test_a_failed_health_check_reconnects_instead_of_raising() -> None:
    """A pooled connection the server dropped fails its health-check PING; the
    client must reconnect rather than fail the command."""
    client = create_redis_client("redis://localhost:6379/0")
    try:
        connection = client.connection_pool.make_connection()
        connection.next_health_check = 0
        connection._send_ping = AsyncMock(  # type: ignore[method-assign]
            side_effect=[ConnectionError("Connection lost"), None]
        )

        await connection.check_health()

        assert connection._send_ping.await_count == 2
    finally:
        await client.aclose()
