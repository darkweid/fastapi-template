"""What infra/backup/bin/wait-archiver asks PostgreSQL about its archiver.

The test server archives nothing, so a schema ahead of pg_catalog stands in for the two
catalog sources and the server's own planner answers the script's statement over them.
"""

import os
from pathlib import Path
import subprocess

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

pytestmark = pytest.mark.asyncio(loop_scope="session")

SCRIPT = Path(__file__).resolve().parents[2] / "infra/backup/bin/wait-archiver"
FAILED = "000000020000000000000007"
WAITING = "000000020000000000000008"


@pytest.fixture
def statements(tmp_path: Path) -> list[str]:
    """The first and the third statement of a run: asked at once, and after 10 seconds."""
    for name, body in (
        (
            "psql",
            f'for last; do :; done; printf "%s\\0" "$last" >> "{tmp_path}/asked"\necho stuck',
        ),
        ("sleep", ":"),
    ):
        stub = tmp_path / name
        stub.write_text(f"#!/bin/sh\n{body}\n")
        stub.chmod(0o755)
    subprocess.run(
        ["/bin/bash", str(SCRIPT)],
        env={
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "ARCHIVER_WAIT_SECONDS": "10",
        },
        capture_output=True,
        check=False,
    )
    asked = (tmp_path / "asked").read_text().split("\0")[:-1]
    assert len(asked) == 3
    return [asked[0], asked[2]]


@pytest.mark.parametrize(
    "archived, failed, ready, at_once, later",
    [
        pytest.param(None, None, False, None, None, id="fresh-server"),
        pytest.param("1 hour", None, False, None, None, id="quiet"),
        pytest.param("1 hour", "2 hours", False, None, None, id="recovered-and-quiet"),
        pytest.param("1 hour", "1 minute", True, FAILED, FAILED, id="failing"),
        pytest.param(None, "1 minute", True, FAILED, FAILED, id="never-archived"),
        pytest.param("2 seconds", "1 second", True, FAILED, FAILED, id="failed-last"),
        # A crash empties the statistics, and the next attempt can be a minute away.
        pytest.param(None, None, True, WAITING, WAITING, id="no-attempt-yet"),
        pytest.param("1 hour", None, True, WAITING, WAITING, id="not-tried-yet"),
        pytest.param("2 seconds", "1 minute", True, WAITING, None, id="moving-queue"),
    ],
)
async def test_only_an_archiver_that_fails_or_has_not_tried_is_stuck(
    db_session: AsyncSession,
    statements: list[str],
    archived: str | None,
    failed: str | None,
    ready: bool,
    at_once: str | None,
    later: str | None,
) -> None:
    for statement in (
        "CREATE SCHEMA archiver",
        "CREATE TABLE archiver.pg_stat_archiver (last_archived_time timestamptz,"
        " last_failed_time timestamptz, last_failed_wal text)",
        "CREATE FUNCTION archiver.pg_ls_archive_statusdir() RETURNS TABLE (name text)"
        " LANGUAGE sql AS $$ SELECT unnest(ARRAY["
        f"'000000020000000000000006.done'{f", '{WAITING}.ready'" if ready else ''}]) $$",
        "SET LOCAL search_path = archiver, pg_catalog",
    ):
        await db_session.execute(text(statement))
    await db_session.execute(
        text(
            "INSERT INTO pg_stat_archiver VALUES (now() - CAST(CAST(:archived AS text)"
            " AS interval), now() - CAST(CAST(:failed AS text) AS interval), :wal)"
        ),
        {"archived": archived, "failed": failed, "wal": FAILED if failed else None},
    )
    answers = [
        (await db_session.execute(text(statement))).scalar_one()
        for statement in statements
    ]
    assert answers == [at_once, later]
