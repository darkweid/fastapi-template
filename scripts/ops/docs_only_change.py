"""A path is documentation only when a rule below names it. GitHub counts a job skipped
through `if:` as a passed required check, so a wrong `true` merges untested code under a
green PR."""

from collections.abc import Iterable
import sys

DOCUMENTATION_DIRECTORY = "docs/"
DOCUMENTATION_FILES = frozenset({"LICENSE"})


def is_documentation(path: str) -> bool:
    return (
        path.endswith(".md")
        or path.startswith(DOCUMENTATION_DIRECTORY)
        or path in DOCUMENTATION_FILES
    )


def changes_are_documentation_only(paths: Iterable[str]) -> bool:
    """False for an empty change set: nothing was compared."""
    changed = list(paths)
    return bool(changed) and all(is_documentation(path) for path in changed)


def main() -> int:
    changed = [line.strip() for line in sys.stdin if line.strip()]
    print("true" if changes_are_documentation_only(changed) else "false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
