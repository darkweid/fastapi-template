from unittest.mock import AsyncMock

import pytest
from redis.asyncio.connection import SSLConnection, UnixDomainSocketConnection
import redis.exceptions as redis_exc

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
            side_effect=redis_exc.ConnectionError("Connection lost")
        )
        connection.connect_check_health = AsyncMock()  # type: ignore[method-assign]

        await connection.check_health()

        # Once, and without the handshake health check that would re-enter
        # this recovery path on every fresh connection.
        connection.connect_check_health.assert_awaited_once_with(check_health=False)
    finally:
        await client.aclose()


async def test_a_command_whose_reply_is_lost_is_not_replayed() -> None:
    """Redis may have run the command before the connection dropped, and an
    INCR replayed on a fresh connection counts twice."""
    client = create_redis_client("redis://localhost:6379/0")
    pool = client.connection_pool
    connection = pool.make_connection()
    connection.send_packed_command = AsyncMock()  # type: ignore[method-assign]
    connection.read_response = AsyncMock(  # type: ignore[method-assign]
        side_effect=redis_exc.ConnectionError("Connection lost")
    )
    pool.get_connection = AsyncMock(return_value=connection)  # type: ignore[method-assign]
    pool.release = AsyncMock()  # type: ignore[method-assign]
    try:
        with pytest.raises(redis_exc.ConnectionError):
            await client.incr("login:failures")

        connection.send_packed_command.assert_awaited_once()
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("url", "transport"),
    [
        ("rediss://localhost:6379/0", SSLConnection),
        ("unix:///var/run/redis.sock", UnixDomainSocketConnection),
    ],
)
def test_the_url_scheme_keeps_its_transport(url: str, transport: type) -> None:
    client = create_redis_client(url)

    assert issubclass(client.connection_pool.connection_class, transport)
