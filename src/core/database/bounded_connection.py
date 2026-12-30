# SQLAlchemy ships this adapter without annotations.
# mypy: disable-error-code="no-untyped-call"
"""
asyncpg connections that give up on a server that stopped answering.

A server-side limit ends nothing once the network drops packets silently: the
client waits for an answer that never comes. asyncpg's own `command_timeout`
raises the builtin TimeoutError, which nothing above the driver can tell from a
failed SMTP or HTTP call, and then waits for the silent server to confirm a
cancel. Closing the connection instead surfaces as an ordinary lost connection:
the request answers 503 and the pool drops the connection.
"""

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import socket
import sys
from typing import Any, cast

from sqlalchemy.dialects.postgresql.asyncpg import (
    AsyncAdapt_asyncpg_connection,
    AsyncAdapt_asyncpg_cursor,
)

from loggers import get_logger

logger = get_logger(__name__)

# The pre-ping asks for nothing, so a live server answers at once.
CONNECTION_CHECK_SECONDS = 5
# What the client waits past the server's own limit, so that the server ends a
# single slow statement itself, with SQLSTATE 57014. In an `executemany` the
# server limits each execution and the client the whole batch, so a long batch
# asks for more time with `set_local_statement_timeout`.
STATEMENT_GRACE_SECONDS = 5
# The server's kernel answers a probe whatever PostgreSQL is busy with, so only a
# lost host or network ends the connection. No TCP_USER_TIMEOUT beside them: it
# also cuts a live server that is slow to read a large batch.
KEEPALIVE_IDLE_SECONDS = 60
KEEPALIVE_INTERVAL_SECONDS = 10
KEEPALIVE_PROBES = 3


def probe_a_silent_server(driver_connection: Any) -> None:
    """Have the kernel end a wait for a server that is gone, in about 90 seconds."""
    # asyncpg offers no public way to its socket.
    connected: socket.socket = driver_connection._transport.get_extra_info("socket")
    if connected.family == socket.AF_UNIX:
        return
    connected.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    # macOS has its own name for the idle time.
    if sys.platform == "darwin":
        idle = socket.TCP_KEEPALIVE
    else:
        idle = socket.TCP_KEEPIDLE
    for option, value in (
        (idle, KEEPALIVE_IDLE_SECONDS),
        (socket.TCP_KEEPINTVL, KEEPALIVE_INTERVAL_SECONDS),
        (socket.TCP_KEEPCNT, KEEPALIVE_PROBES),
    ):
        connected.setsockopt(socket.IPPROTO_TCP, option, value)


def end_paused_writes_on_close(driver_connection: Any) -> None:
    """
    A batch larger than the socket buffers waits for permission to write, which
    asyncpg never gives once the connection is lost.
    """
    # The connection has already let go of its protocol when the listener runs.
    protocol = driver_connection._protocol
    driver_connection.add_termination_listener(lambda _: protocol.resume_writing())


class _BoundedCursor(AsyncAdapt_asyncpg_cursor):
    __slots__ = ()

    async def _prepare_and_execute(self, operation: Any, parameters: Any) -> None:
        connection = cast(BoundedConnection, self._adapt_connection)
        with connection.closed_after(connection.statement_bound):
            await super()._prepare_and_execute(operation, parameters)

    async def _executemany(self, operation: Any, seq_of_parameters: Any) -> Any:
        connection = cast(BoundedConnection, self._adapt_connection)
        with connection.closed_after(connection.statement_bound):
            return await super()._executemany(operation, seq_of_parameters)


class BoundedConnection(AsyncAdapt_asyncpg_connection):
    """
    Closes itself when a call outlasts its bound.

    The pre-ping is always bounded. Statements, COMMIT and ROLLBACK are bounded
    only where the server limits statements too: on an engine without
    `statement_timeout` (the tasks pool) and in a server-side cursor (`stream()`)
    only the kernel notices a dead connection: about 90 seconds into a wait for
    an answer, about 15 minutes on Linux when what was sent never arrived.
    """

    __slots__ = ("_default_bound", "statement_bound")
    _cursor_cls = _BoundedCursor

    def __init__(
        self, *args: Any, statement_timeout_seconds: float, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._default_bound = (
            statement_timeout_seconds + STATEMENT_GRACE_SECONDS
            if statement_timeout_seconds
            else None
        )
        self.statement_bound = self._default_bound

    def allow_statement_timeout(self, seconds: float) -> None:
        """Keep the bound above a server limit raised until the transaction ends."""
        if self.statement_bound is not None:
            # Never lower: rolling back a savepoint restores a higher server limit
            # without a word to the client.
            self.statement_bound = max(
                self.statement_bound, seconds + STATEMENT_GRACE_SECONDS
            )

    @contextmanager
    def closed_after(self, seconds: float | None) -> Iterator[None]:
        if seconds is None:
            yield
            return
        watchdog = asyncio.get_running_loop().call_later(
            seconds, self._give_up, seconds
        )
        try:
            yield
        finally:
            watchdog.cancel()

    def _give_up(self, seconds: float) -> None:
        logger.warning("No answer from the database in %s s, closing it", seconds)
        self._connection.terminate()

    def ping(self) -> None:
        with self.closed_after(CONNECTION_CHECK_SECONDS):
            super().ping()

    def commit(self) -> None:
        try:
            with self.closed_after(self.statement_bound):
                super().commit()
        finally:
            self.statement_bound = self._default_bound

    def rollback(self) -> None:
        try:
            with self.closed_after(self.statement_bound):
                super().rollback()
        finally:
            self.statement_bound = self._default_bound
