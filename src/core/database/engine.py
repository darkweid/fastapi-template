import math
import ssl
from typing import Any, cast

from sqlalchemy import event
from sqlalchemy.engine import Dialect
from sqlalchemy.engine.interfaces import DBAPIConnection
from sqlalchemy.ext.asyncio import create_async_engine

from src.core.database.bounded_connection import (
    BoundedConnection,
    end_paused_writes_on_close,
    probe_a_silent_server,
)
from src.main.config import config

DATABASE_URL = config.postgres.dsn_async
POOL_TIMEOUT_SECONDS = 30
POOL_RECYCLE_SECONDS = 60 * 30
# asyncpg's default is 60 seconds, as long as nginx waits for the whole answer.
CONNECT_TIMEOUT_SECONDS = 10
# SQLAlchemy's own connection options, which asyncpg does not know.
_ADAPTER_OPTIONS = ("prepared_statement_cache_size", "prepared_statement_name_func")


def session_timeouts(
    *,
    statement_timeout_seconds: float = 0,
    idle_in_transaction_timeout_seconds: float = 0,
) -> dict[str, Any]:
    """
    asyncpg `connect_args` that set session-level timeouts at connection startup.

    They are session defaults, so `set_local_statement_timeout` still raises
    or lowers the statement cap for one transaction. Both are always sent: a 0
    goes out as "0", so "no limit" holds even where the server has a global
    timeout of its own (ALTER SYSTEM, postgresql.conf). Values are whole
    milliseconds, rounded up so a sub-millisecond setting does not become 0 and
    switch the limit off.
    """
    settings = {
        name: str(math.ceil(seconds * 1000))
        for name, seconds in (
            ("statement_timeout", statement_timeout_seconds),
            (
                "idle_in_transaction_session_timeout",
                idle_in_transaction_timeout_seconds,
            ),
        )
    }
    return {"server_settings": settings}


def connect_or_operational_error(
    dialect: Dialect,
    _connection_record: Any,
    cargs: list[Any],
    cparams: dict[str, Any],
) -> DBAPIConnection:
    """
    `do_connect` listener: a server that cannot be reached is an OperationalError,
    and one that stops answering later is a lost connection (`BoundedConnection`).

    asyncpg raises a bare OSError there (refused, unresolved host, connect
    timeout), which SQLAlchemy lets through unwrapped. Past this point it could
    not be told from a failed SMTP or HTTP call, so nothing else may turn an
    OSError or a TimeoutError into a database outage.

    It opens the connection itself, which ends the event: a listener that edits
    `cparams` (a rotated password) must be registered before this one, at the end
    of this module, or it never runs. SQLAlchemy ignores `insert=True` here.
    """
    try:
        connection: Any = dialect.connect(*cargs, **cparams)
    except ssl.SSLCertVerificationError:
        # An OSError too, but a misconfiguration: no later try succeeds.
        raise
    except OSError as error:
        dbapi: Any = dialect.loaded_dbapi
        raise dbapi.OperationalError(type(error).__name__) from error
    end_paused_writes_on_close(connection.driver_connection)
    probe_a_silent_server(connection.driver_connection)
    server_settings = cparams.get("server_settings", {})
    bounded = BoundedConnection(
        dialect.loaded_dbapi,
        connection.driver_connection,
        statement_timeout_seconds=(
            int(server_settings.get("statement_timeout", 0)) / 1000
        ),
        **{name: cparams[name] for name in _ADAPTER_OPTIONS if name in cparams},
    )
    return cast(DBAPIConnection, bounded)


engine = create_async_engine(
    DATABASE_URL,
    echo=config.postgres.DB_ECHO,
    # A driver error otherwise renders its bound values into str(exc)
    # ("[parameters: ...]"), which reaches logs and Sentry: phones, emails,
    # password hashes. Every engine, migrations included, hides them.
    hide_parameters=True,
    pool_size=config.postgres.DB_POOL_SIZE,
    max_overflow=config.postgres.DB_MAX_OVERFLOW,
    pool_timeout=POOL_TIMEOUT_SECONDS,
    pool_recycle=POOL_RECYCLE_SECONDS,
    pool_pre_ping=True,
    connect_args={
        "timeout": CONNECT_TIMEOUT_SECONDS,
        **session_timeouts(
            statement_timeout_seconds=config.postgres.DB_STATEMENT_TIMEOUT_SECONDS,
            idle_in_transaction_timeout_seconds=(
                config.postgres.DB_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS
            ),
        ),
    },
)

# Isolated pool for background-task workers. Defaults sum to 20 to match
# --max-async-tasks 20 on the worker command (infra/docker-compose.yml):
# even if every concurrent task grabs a session, nobody hits pool_timeout.
# Migrations build their own engine (migrations/env.py) with a lock limit only and
# without the listener below: a command has no 503 to answer, and its operator
# is served better by the original error.
tasks_engine = create_async_engine(
    DATABASE_URL,
    echo=config.postgres.DB_ECHO,
    hide_parameters=True,
    pool_size=config.postgres.DB_TASKS_POOL_SIZE,
    max_overflow=config.postgres.DB_TASKS_MAX_OVERFLOW,
    pool_timeout=POOL_TIMEOUT_SECONDS,
    pool_recycle=POOL_RECYCLE_SECONDS,
    pool_pre_ping=True,
    connect_args={
        "timeout": CONNECT_TIMEOUT_SECONDS,
        **session_timeouts(
            idle_in_transaction_timeout_seconds=(
                config.postgres.DB_TASKS_IDLE_IN_TRANSACTION_TIMEOUT_SECONDS
            ),
        ),
    },
)

for application_engine in (engine, tasks_engine):
    event.listen(
        application_engine.sync_engine, "do_connect", connect_or_operational_error
    )
