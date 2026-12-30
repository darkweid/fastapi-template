#!/usr/bin/env python3
"""Reads `pgbackrest --output=json info` from stdin, for the restore scripts.

check-restore <target> <backup> <timeline> <major> <command that runs pgbackrest>
                        exits 1 with the reason unless a restore can succeed: a healthy
                        stanza with a backup, a target that is neither in the future nor
                        older than the oldest backup nor past a fork, and a starting
                        backup of this major version, on the branch the recovery
                        follows and with no damaged page. pgBackRest and PostgreSQL find
                        these out only after the services stop. All but the major and the
                        command may be empty. A backup given by its label may hold
                        damaged pages: then it prints the warning to repeat at the end.
restore-size <target> <backup>  prints the bytes the data of that backup takes.
newest-wal <target> <backup>  prints the newest segment of that backup's cluster, if any.

Runs on the host next to check_env.py, so it stays on the standard library.
"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
import json
import re
import subprocess  # nosec B404
import sys
from typing import Any, Callable, NamedTuple

SHORT_OFFSET = re.compile(r"([+-]\d{2})$")
# PostgreSQL trims trailing zeros; Python before 3.11 reads three or six digits only.
FRACTION = re.compile(r"\.(\d{1,6})(?=[+-]|$)")
# parent timeline, switch position, reason (src/backend/access/transam/xlog.c).
HISTORY_LINE = re.compile(r"^(\d+)\s+([0-9A-Fa-f]+/[0-9A-Fa-f]+)\s+(.*)$")
STOP_REASON = re.compile(r"^(before|after) (.+)$")
NO_TARGET_REASON = "no recovery target specified"
OWN_TIMELINE = "current"

# Runs pgbackrest with these arguments and returns its output; ValueError when it fails.
PgBackRest = Callable[..., str]


def parse_target(target: str) -> datetime:
    """A target as pgBackRest takes it; without an offset it is UTC, the server's zone."""
    padded = FRACTION.sub(lambda m: "." + m.group(1).ljust(6, "0"), target.strip())
    moment = datetime.fromisoformat(SHORT_OFFSET.sub(r"\1:00", padded))
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment


def starting_backup(
    stanza: dict[str, Any], target: str | None, label: str
) -> dict[str, Any] | None:
    """The backup pgBackRest restores: the one named, or the newest that ended before
    the target."""
    moment = parse_target(target).timestamp() if target else None
    backups: list[dict[str, Any]] = stanza["backup"]
    for backup in backups[::-1]:
        if label:
            if backup["label"] == label:
                return backup
        elif moment is None or backup["timestamp"]["stop"] < moment:
            return backup
    return None


def restore_size(stanza: dict[str, Any], target: str | None, label: str) -> int:
    backup = starting_backup(stanza, target, label)
    return int(backup["info"]["size"]) if backup else 0


def cluster_archive(
    stanza: dict[str, Any], backup: dict[str, Any]
) -> dict[str, Any] | None:
    """After a major upgrade the last archive is of another cluster than an old backup."""
    archives: list[dict[str, Any]] = stanza.get("archive", [])
    for archive in archives:
        if archive["database"]["id"] == backup["database"]["id"]:
            return archive
    return None


def newest_wal(stanza: dict[str, Any], target: str | None, label: str) -> str:
    backup = starting_backup(stanza, target, label)
    archive = cluster_archive(stanza, backup) if backup else None
    return (archive or {}).get("max") or ""


def restore_problem(
    stanza: dict[str, Any],
    target: str | None,
    now: datetime,
    pgbackrest: PgBackRest,
    *,
    major: str,
    label: str = "",
    timeline: str = "",
) -> str | None:
    status = stanza["status"]
    if status["code"] != 0:
        return f"the stanza is not healthy: {status['message']}"
    backups = stanza["backup"]
    if not backups:
        return "the repository holds no backup"
    if starting_backup(stanza, None, label) is None:
        return f"the repository holds no backup {label}"
    if target:
        try:
            moment = parse_target(target)
        except ValueError:
            return f"cannot read target '{target}'; use '2026-10-30 14:03:00+00'"
        if moment > now:
            return f"target '{target}' is in the future; omit it to restore to the latest point"
        oldest_stop = min(backup["timestamp"]["stop"] for backup in backups)
        oldest = datetime.fromtimestamp(oldest_stop, tz=timezone.utc)
        if moment <= oldest:
            return (
                f"target '{target}' is older than the oldest backup, which ended at "
                f"{oldest}"
            )
    backup = starting_backup(stanza, target, label)
    if backup is None:
        return None
    if target and backup["timestamp"]["stop"] >= moment.timestamp():
        return f"backup {label} ended after the target '{target}'"
    return cluster_problem(stanza, backup, major, label) or start_problem(
        stanza, backup, target, pgbackrest, label, timeline
    )


def cluster_problem(
    stanza: dict[str, Any], backup: dict[str, Any], major: str, named: str
) -> str | None:
    """Naming a backup accepts, on the old version, a cluster from before the upgrade."""
    label = backup["label"]
    versions = {database["id"]: database["version"] for database in stanza["db"]}
    version = versions[backup["database"]["id"]]
    if version != major:
        return (
            f"backup {label} is of PostgreSQL {version}, and this checkout runs {major}, "
            "which cannot start on it (docs/readme/backups.md, A new major version of "
            "PostgreSQL)"
        )
    if not named and backup["database"]["id"] != stanza["db"][-1]["id"]:
        return (
            f"backup {label} is of the cluster before the last stanza-upgrade: the current "
            f"one has none. Restore it on purpose with backup={label}, then, before the "
            "deploy, run docker compose --env-file .env -f infra/docker-compose.yml exec -T "
            "-u postgres postgres pgbackrest --stanza=main stanza-upgrade "
            "(docs/readme/backups.md, A new major version of PostgreSQL)"
        )
    return None


def parse_position(position: str) -> int:
    """Not comparable as text: the halves are hexadecimal without leading zeros."""
    high, low = position.split("/")
    return (int(high, 16) << 32) + int(low, 16)


def wal_end(backup: dict[str, Any]) -> tuple[int, int] | None:
    """The timeline and the position a backup ends at; None for one of a stopped server."""
    segment = backup["archive"]["stop"]
    if not segment:
        return None
    return int(segment[:8], 16), parse_position(backup["lsn"]["stop"])


class Branch(NamedTuple):
    """The timeline a recovery follows and where each of its parents was left. The number
    of a timeline says nothing: its backups are on the branch up to the fork only, and a
    lower timeline can be an abandoned sibling."""

    timeline: int
    left: dict[int, int]

    def holds(self, backup: dict[str, Any]) -> bool:
        end = wal_end(backup)
        if end is None:
            return False
        timeline, position = end
        return timeline == self.timeline or position <= self.left.get(timeline, -1)


def read_histories(pgbackrest: PgBackRest, archive_id: str) -> dict[int, int]:
    """Timeline number to the time its .history reached the repository. The file's name
    is the number in hexadecimal."""
    listing = pgbackrest(
        "--output=json",
        r"--filter=\.history$",
        "repo-ls",
        f"archive/main/{archive_id}",
    )
    return {
        int(name.split(".")[0], 16): entry["time"]
        for name, entry in json.loads(listing).items()
        if name.endswith(".history")
    }


def history_lines(history: str) -> list[str]:
    return [
        line.strip()
        for line in history.splitlines()
        if line.strip() and not line.startswith("#")
    ]


def parents_left(history: str) -> dict[int, int]:
    left = {}
    for line in history_lines(history):
        match = HISTORY_LINE.match(line)
        if not match:
            raise ValueError(f"cannot read the line '{line}'")
        left[int(match.group(1))] = parse_position(match.group(2))
    return left


def start_problem(
    stanza: dict[str, Any],
    backup: dict[str, Any],
    target: str | None,
    pgbackrest: PgBackRest,
    named: str,
    timeline: str,
) -> str | None:
    label = backup["label"]
    end = wal_end(backup)
    if timeline == OWN_TIMELINE:
        return damage_problem(
            stanza, backup, Branch(end[0] if end else 0, {}), named, timeline
        )
    if timeline and not timeline.isdecimal():
        return f"cannot read timeline '{timeline}': it is a number, or '{OWN_TIMELINE}'"
    own_way = (
        f"timeline={OWN_TIMELINE} needs no history: it follows the timeline of backup "
        f"{label} alone, without what any later one holds. The server may then open a "
        "timeline number the repository already holds; the restore says so at its end, and "
        "archiving needs a new PGBACKREST_REPO1_PATH (docs/readme/backups.md, A lost "
        "timeline history)"
    )
    bring_back = (
        "Bring the file back first: a delete marker or a newer version hides it. If it is "
        f"gone, {own_way}"
    )
    archive = cluster_archive(stanza, backup)
    try:
        created = read_histories(pgbackrest, archive["id"]) if archive else {}
        ends = [
            wal_end(other)
            for other in stanza["backup"]
            if other["database"] == backup["database"]
        ]
        # A timeline with no history file and no backup still shows in the WAL.
        newest_segment = (archive or {}).get("max") or "00000001"
        newest = max(
            int(newest_segment[:8], 16),
            *created,
            *(other[0] for other in ends if other),
        )
        followed = int(timeline) if timeline else newest
        history = ""
        if archive and followed in created:
            history = pgbackrest(
                "repo-get", f"archive/main/{archive['id']}/{followed:08X}.history"
            )
        branch = Branch(followed, parents_left(history))
    except ValueError as error:
        return f"cannot read the timeline history: {error}. {bring_back}"
    if followed > newest:
        return f"the repository holds no timeline {followed}, the newest is {newest}"
    # To the newest timeline PostgreSQL probes one number after another, and it stops at the
    # first file it misses.
    first = followed if timeline or not end else end[0] + 1
    for number in range(max(first, 2), followed + 1):
        if number not in created:
            return (
                f"the repository lacks {number:08X}.history, the history of timeline "
                f"{number}. {bring_back}"
            )
    if target and history and not timeline:
        problem = fork_problem(history, target, created)
        if problem:
            return problem
    if branch.holds(backup):
        return damage_problem(stanza, backup, branch, named, timeline)
    if end is None:
        return (
            f"cannot tell whether timeline {followed} goes on from backup {label}: it was "
            f"taken from a stopped server and has no WAL position. {own_way}"
        )
    clean = clean_backup(stanza, backup, branch, timeline)
    way_out = f"start from {clean}" if clean else "there is no clean one before it"
    # Naming a damaged backup accepts its damage.
    start = "" if backup.get("error") and not named else f"backup={label} "
    return (
        f"backup {label} is past a fork: a restore follows timeline {followed}, which does "
        f"not hold the end of this backup on timeline {end[0]}. Either this database was "
        "restored to an earlier moment after it, or an old box still writes into this "
        f"repository (then stop it). For timeline {followed}, {way_out}, or take the data "
        f"of timeline {end[0]} with {start}timeline={end[0]} "
        "(docs/readme/backups.md, A backup past a fork)"
    )


def clean_backup(
    stanza: dict[str, Any], backup: dict[str, Any], branch: Branch, timeline: str
) -> str:
    """The way to name the newest clean backup of the branch before this one."""
    backups: list[dict[str, Any]] = stanza["backup"]
    for candidate in backups[: backups.index(backup)][::-1]:
        if (
            candidate["database"] == backup["database"]
            and not candidate.get("error")
            and branch.holds(candidate)
        ):
            suffix = f" timeline={timeline}" if timeline else ""
            return f"the newest clean backup before it with backup={candidate['label']}{suffix}"
    return ""


def damage_problem(
    stanza: dict[str, Any],
    backup: dict[str, Any],
    branch: Branch,
    named: str,
    timeline: str,
) -> str | None:
    """A page damaged on the disk is whole in an older clean backup with the WAL after it,
    so that way loses nothing. Naming a backup accepts its damage."""
    if named or not backup.get("error"):
        return None
    label = backup["label"]
    clean = clean_backup(stanza, backup, branch, timeline)
    of_timeline = " of this timeline" if timeline == OWN_TIMELINE else ""
    way_out = (
        f"Start from {clean}, which replays more WAL"
        if clean
        else f"The repository holds no clean backup{of_timeline} before it"
    )
    suffix = f" timeline={timeline}" if timeline else ""
    return (
        f"backup {label} holds damaged pages. {way_out}, or take the damage along with "
        f"backup={label}{suffix} (docs/readme/backups.md, Damaged pages)"
    )


def damage_warning(stanza: dict[str, Any], target: str | None, label: str) -> str:
    backup = starting_backup(stanza, target, label)
    if not backup or not backup.get("error"):
        return ""
    return (
        f"backup {backup['label']} holds damaged pages, and so does the data restored "
        "from it: reading one fails (docs/readme/backups.md, Damaged pages)"
    )


def fork_problem(history: str, target: str, created: dict[int, int]) -> str | None:
    """A moment after a restore's stop but before its branch existed lies only on the
    parent, and a recovery following this branch never replays it: the server comes up on
    older data with exit 0. A moment after the branch was created lies on the branch and
    is fine. A fork with no target (a restore to latest) ended at the end of its
    parent and hides nothing. A branch whose .history arrived late only refuses more.
    Expire removes old .history files; timeline numbers only grow with time, so the next
    one still in the repository bounds the time of a removed one."""
    moment = parse_target(target)
    lines = history_lines(history)
    parsed = [HISTORY_LINE.match(line) for line in lines]
    parents = [int(match.group(1)) if match else None for match in parsed]
    children = [*parents[1:], max(created, default=None)]
    for line, match, child in zip(lines, parsed, children, strict=True):
        reason = match.group(3).strip() if match else ""
        if reason == NO_TARGET_REASON:
            continue
        stop = STOP_REASON.match(reason)
        if not match or not stop:
            return f"cannot read the timeline history line '{line}'"
        stopped_at = parse_target(stop.group(2))
        passed = (
            moment >= stopped_at if stop.group(1) == "before" else moment > stopped_at
        )
        born = [
            time for number, time in created.items() if child is None or number >= child
        ]
        if passed and (not born or moment.timestamp() < min(born)):
            return (
                f"a restore left timeline {match.group(1)} at {stop.group(2)}, and target "
                f"'{target}' lies between that and the restore itself: only that "
                "timeline holds it, and a restore follows the newest branch, which stops "
                f"at the fork with older data. Name the timeline with timeline={match.group(1)}"
            )
    return None


def run_pgbackrest(command: list[str], *arguments: str) -> str:
    """Its errors arrive on stdout."""
    result = subprocess.run(  # nosec B603
        [*command, "--stanza=main", *arguments],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(f"pgbackrest failed: {result.stdout.strip()}")
    return result.stdout


def main() -> int:
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    info = sys.stdin.read()
    try:
        stanza = json.loads(info)[0]
    except ValueError:
        first_line = info.partition("\n")[0]
        print(
            "cannot parse pgbackrest info: not JSON, a wrong passphrase is the usual "
            f"cause: {first_line}",
            file=sys.stderr,
        )
        return 1
    if command == "restore-size" and len(sys.argv) == 4:
        print(restore_size(stanza, sys.argv[2], sys.argv[3]))
        return 0
    if command == "check-restore" and len(sys.argv) > 6:
        target, label, timeline, major = sys.argv[2:6]
        problem = restore_problem(
            stanza,
            target,
            datetime.now(timezone.utc),
            partial(run_pgbackrest, sys.argv[6:]),
            major=major,
            label=label,
            timeline=timeline,
        )
        if problem:
            print(problem, file=sys.stderr)
            return 1
        warning = damage_warning(stanza, target, label)
        if warning:
            print(warning)
        return 0
    if command == "newest-wal" and len(sys.argv) == 4:
        print(newest_wal(stanza, sys.argv[2], sys.argv[3]))
        return 0
    print(
        "usage: backup_info.py check-restore <target> <backup> <timeline> <major>"
        " <command that runs pgbackrest> | restore-size <target> <backup>"
        " | newest-wal <target> <backup>",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main())
