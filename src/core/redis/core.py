from urllib.parse import urlsplit

from redis.asyncio import Redis
from redis.asyncio.connection import (
    AbstractConnection,
    Connection,
    SSLConnection,
    UnixDomainSocketConnection,
)
from redis.exceptions import ConnectionError, TimeoutError


class _ReconnectOnFailedHealthCheck(AbstractConnection):
    """Reopens a pooled connection whose health-check PING failed.

    redis-py builds connections with zero retries, so a PING that hits a
    connection the server or network dropped raises instead of reconnecting.
    A client-wide retry would fix that but also replay commands whose reply
    was lost, and INCR-style commands are not safe to replay. The PING runs
    before the command is written, so reconnecting here sends the command once.
    """

    async def check_health(self) -> None:
        try:
            await super().check_health()  # type: ignore[no-untyped-call]
        except (ConnectionError, TimeoutError):
            # The failed PING already disconnected; one fresh connect, which
            # raises if Redis is really down. The handshake skips its own health
            # check: the PING deadline has not moved, so it would fail again and
            # land back here.
            await self.connect_check_health(check_health=False)


class _HealthCheckedConnection(_ReconnectOnFailedHealthCheck, Connection):
    pass


class _HealthCheckedSSLConnection(_ReconnectOnFailedHealthCheck, SSLConnection):
    pass


class _HealthCheckedUnixConnection(
    _ReconnectOnFailedHealthCheck, UnixDomainSocketConnection
):
    pass


_CONNECTION_CLASSES: dict[str, type[AbstractConnection]] = {
    "redis": _HealthCheckedConnection,
    "rediss": _HealthCheckedSSLConnection,
    "unix": _HealthCheckedUnixConnection,
}


def create_redis_client(
    connection_url: str,
    *,
    socket_timeout: float = 5.0,
    socket_connect_timeout: float = 5.0,
    health_check_interval: int = 30,
) -> Redis:
    """Create a Redis async client from URL. Connects lazily, on first command.

    Decoding is not a parameter: the auth layer compares Lua verdicts and
    stored jti values against string literals, and every one of those
    comparisons is wrong against bytes. No caller may ask for the other one.
    """
    return Redis.from_url(
        connection_url,
        decode_responses=True,
        socket_timeout=socket_timeout,
        socket_connect_timeout=socket_connect_timeout,
        health_check_interval=health_check_interval,
        connection_class=_CONNECTION_CLASSES.get(
            urlsplit(connection_url).scheme, _HealthCheckedConnection
        ),
    )
