import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]

# As uvicorn starts: its own logging setup first, then the import of the application.
SERVER = """
import asyncio
import logging
import uvicorn
from sqlalchemy.exc import DBAPIError

uvicorn.Config("src.main.web:app").load()
server = logging.getLogger("uvicorn.error")
server.info('%s - "WebSocket %s" [accepted]', "peer", "/ws?token=abc")
server.error("broken")

async def main():
    asyncio.get_running_loop().call_exception_handler({
        "message": "Task exception was never retrieved",
        "exception": DBAPIError("SELECT 1", None, ValueError("-".join(("row", "value")))),
    })

asyncio.run(main())
"""


# A real server whose application fails where `sys.argv[1]` says. Redis is stubbed.
FAILING_LIFESPAN = """
from contextlib import asynccontextmanager
import sys
from unittest.mock import AsyncMock
from fastapi import APIRouter
from sqlalchemy.exc import DBAPIError
import uvicorn

# Before the application is imported, as the servers do.
config = uvicorn.Config("__main__:app", host="127.0.0.1", port=0)
import src.main.lifespan as steps
import src.main.web as web

where = sys.argv[1]

async def refuse(*_):
    raise DBAPIError("SELECT 1", None, ValueError("-".join(("row", "value"))))

@asynccontextmanager
async def step_of_a_router(_):
    await refuse()
    yield

steps.verify_redis_client = refuse if where == "startup" else AsyncMock()
steps.FastAPILimiter.init = AsyncMock()
steps.close_http_clients = refuse if where == "shutdown" else AsyncMock()
app = web.get_application()
if where == "router":
    app.include_router(APIRouter(lifespan=step_of_a_router))
server = uvicorn.Server(config)
server.should_exit = True
server.run()
"""


@pytest.mark.parametrize(
    ("where", "phase"),
    [("startup", "startup"), ("router", "startup"), ("shutdown", "shutdown")],
)
def test_a_failed_start_or_stop_is_told_once_and_readably(
    where: str, phase: str
) -> None:
    """Starlette hands the server the traceback as text, which prints as one
    escaped line with the driver's words in it."""
    completed = subprocess.run(
        [sys.executable, "-c", FAILING_LIFESPAN, where],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={**os.environ, "TESTING": "true", "LOG_JSON": "false", "LOG_LEVEL": "INFO"},
        timeout=60,
        check=False,
    )

    printed = completed.stdout + completed.stderr
    lines = completed.stderr.splitlines()
    assert "row-value" not in printed
    assert printed.count("Traceback (most recent call last)") == 1, printed
    assert "  Traceback (most recent call last):" in lines
    assert any(line.endswith("in refuse") for line in lines)
    assert "DBAPIError driver=ValueError" in completed.stderr
    assert printed.count(f"Application {phase} failed. Exiting.") == 1


def test_the_servers_and_asyncio_log_through_the_project_handler() -> None:
    completed = subprocess.run(
        [sys.executable, "-c", SERVER],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env={**os.environ, "TESTING": "true", "LOG_JSON": "false", "LOG_LEVEL": "INFO"},
        timeout=60,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    printed = completed.stdout + completed.stderr
    accepted = '|[-]| uvicorn.error: peer - "WebSocket /ws" [accepted]\n'
    assert completed.stdout.count(accepted) == 1
    assert printed.count("[accepted]") == 1
    assert completed.stderr.count("|[-]| uvicorn.error: broken\n") == 1
    assert printed.count("broken") == 1
    assert "|[-]| asyncio: Task exception was never retrieved\n" in completed.stderr
    assert "DBAPIError driver=ValueError" in completed.stderr
    assert "row-value" not in printed
