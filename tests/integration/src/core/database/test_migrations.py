"""The Alembic chain against a real, empty database.

Only a live PostgreSQL can answer these: whether every revision applies from scratch, and
whether the models and the migrations still describe the same schema.
"""

import asyncio
from pathlib import Path
import subprocess
import sys

from alembic.script import ScriptDirectory
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from tests.integration.conftest import REPO_ROOT, ScratchDatabase

pytestmark = pytest.mark.asyncio(loop_scope="session")

EXPECTED_TABLES = {"users", "event_logs", "outbox_messages"}


async def test_chain_applies_to_a_clean_database(
    integration_engine: AsyncEngine,
) -> None:
    """`migrated_database` ran `alembic upgrade head` against an empty database.

    The container carries no volume, so the run really did start from nothing; a
    non-zero exit would already have failed the fixture. What is left to check is that
    the chain ended on a single revision and produced the tables the models declare.
    """
    async with integration_engine.connect() as connection:
        revisions = (
            (await connection.execute(text("SELECT version_num FROM alembic_version")))
            .scalars()
            .all()
        )
        tables = (
            (
                await connection.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                )
            )
            .scalars()
            .all()
        )

    assert len(revisions) == 1
    assert EXPECTED_TABLES <= set(tables)


async def test_models_and_migrations_do_not_drift(
    migrated_database: None, alembic_env: dict[str, str]
) -> None:
    """`alembic check` must find nothing to autogenerate.

    This is the test that catches a model edited without a migration: the diff exists
    only against a database that has the whole chain applied, so no fake can stand in.
    """
    # to_thread, not a bare call: `subprocess.run` blocks, and the engine fixture shares
    # this event loop with every other test in the session.
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "check"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=alembic_env,
    )

    assert result.returncode == 0, (
        "Models and migrations have drifted apart; run `make migration`.\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )


async def test_the_chain_reverses_and_reapplies(
    scratch_database: ScratchDatabase,
) -> None:
    """Nothing in this repository ever runs a downgrade, so a wrong reverse direction -
    a DROP ordered against a foreign key, an enum type left behind - reaches a release
    unnoticed.

    Runs on a database of its own: a downgrade fails over rows other tests left
    behind, and taking the schema away would pull it out from under whatever test the
    random order runs next.
    """
    for command in (["downgrade", "base"], ["upgrade", "head"]):
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", *command],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            env=scratch_database.alembic_env,
        )

        assert result.returncode == 0, (
            f"`alembic {' '.join(command)}` failed.\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )

    async with scratch_database.engine.connect() as connection:
        tables = (
            (
                await connection.execute(
                    text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                )
            )
            .scalars()
            .all()
        )

    assert EXPECTED_TABLES <= set(tables)


async def test_event_object_types_survive_the_change_to_text_and_back(
    scratch_database: ScratchDatabase,
) -> None:
    """The enum stored member names and the column stores values: a row kept as
    `USER` would no longer match the `user` filter."""

    async def alembic(*command: str) -> None:
        result = await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-m", "alembic", *command],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            env=scratch_database.alembic_env,
        )
        assert result.returncode == 0, result.stderr

    async def stored() -> list[str | None]:
        async with scratch_database.engine.connect() as connection:
            rows = await connection.scalars(
                text("SELECT object_type::text FROM event_logs ORDER BY event_type")
            )
            return list(rows)

    await alembic("downgrade", "b7e2d94c60a1")
    async with scratch_database.engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO event_logs"
                " (id, actor_type, object_type, event_type, payload, created_at)"
                " VALUES (gen_random_uuid(), 'SYSTEM', 'USER', 'a', '{}', now()),"
                " (gen_random_uuid(), 'SYSTEM', 'NOTE', 'b', '{}', now()),"
                " (gen_random_uuid(), 'SYSTEM', NULL, 'c', '{}', now())"
            )
        )

    await alembic("upgrade", "c4a9e1f7b352")
    assert await stored() == ["user", "note", None]
    async with scratch_database.engine.connect() as connection:
        assert not await connection.scalar(
            text("SELECT count(*) FROM pg_type WHERE typname = 'objecttype'")
        )

    await alembic("downgrade", "b7e2d94c60a1")
    assert await stored() == ["USER", "NOTE", None]


NEW_VALUE_MIGRATION = """
from alembic import op

revision = "aaaaaaaaaaa1"
down_revision = "{head}"


def upgrade() -> None:
    op.execute("ALTER TYPE userrole ADD VALUE 'TESTER'")
"""

LOCKING_MIGRATION = """
from alembic import op

revision = "aaaaaaaaaaa2"
down_revision = "aaaaaaaaaaa1"


def upgrade() -> None:
    op.execute("UPDATE users SET role = 'TESTER' WHERE false")
    op.execute("ALTER TABLE event_logs ADD COLUMN extra integer")
"""


async def test_a_migration_gives_up_on_a_lock_and_keeps_the_ones_before_it(
    scratch_database: ScratchDatabase, tmp_path: Path
) -> None:
    """A migration that waits behind a long transaction blocks every later query
    on its table. The first revision here also adds an enum value the second one
    uses, which PostgreSQL refuses within one transaction."""
    config = (REPO_ROOT / "alembic.ini").read_text()
    versions = tmp_path / "versions"
    versions.mkdir()
    head = ScriptDirectory(str(REPO_ROOT / "migrations")).get_current_head()
    (versions / "one.py").write_text(NEW_VALUE_MIGRATION.format(head=head))
    (versions / "two.py").write_text(LOCKING_MIGRATION)
    (tmp_path / "alembic.ini").write_text(
        config.replace(
            "[alembic]",
            "[alembic]\npath_separator = newline\nversion_locations =\n"
            f"  {REPO_ROOT / 'migrations' / 'versions'}\n  {versions}",
            1,
        )
    )

    async def upgrade() -> subprocess.CompletedProcess[str]:
        return await asyncio.to_thread(
            subprocess.run,
            [
                *(sys.executable, "-m", "alembic"),
                *("-c", str(tmp_path / "alembic.ini"), "upgrade", "head"),
            ],
            capture_output=True,
            text=True,
            cwd=REPO_ROOT,
            env=scratch_database.alembic_env,
            timeout=30,
        )

    async def revision() -> str:
        async with scratch_database.engine.connect() as connection:
            return str(
                await connection.scalar(text("SELECT version_num FROM alembic_version"))
            )

    async with scratch_database.engine.connect() as reader:
        await reader.execute(text("SELECT count(*) FROM event_logs"))
        blocked = await upgrade()

    assert "lock timeout" in blocked.stderr
    assert await revision() == "aaaaaaaaaaa1"

    retried = await upgrade()

    assert retried.returncode == 0, retried.stderr
    assert await revision() == "aaaaaaaaaaa2"


async def test_the_sql_script_gives_up_on_a_lock_too(
    alembic_env: dict[str, str],
) -> None:
    """The script runs through psql, where the engine's settings do not apply."""
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "alembic", "upgrade", "head", "--sql"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=alembic_env,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.startswith("SET lock_timeout = '5s';")
