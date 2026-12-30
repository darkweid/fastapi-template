import os
from pathlib import Path
import subprocess
import sys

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
