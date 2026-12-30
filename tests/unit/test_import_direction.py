"""Which package may import which. A wrong import works on the day it is written, and
shows later: a module that cannot be deleted, or a second realm tied to the first."""

import ast
from collections.abc import Iterator
from importlib.util import resolve_name
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

# What a module offers the others. Its repositories, services, use cases, schemas and
# the rest are its own: another module goes through the unit of work.
OFFERED_BY_ANY = ("models", "enums")
OFFERED = {
    # Who is calling, and what they may do.
    "user": ("auth.dependencies", "auth.permissions"),
    # What a use case needs to record an event.
    "event_log": ("actor", "changes", "events"),
}

# Files of `src/core` that know the domains, with the reason.
CORE_EXCEPTIONS = {
    "src.core.database.uow.application": "gives every repository as a property",
    "src.core.database.uow.event_subscribers": "names the event type of a subscriber",
}


def _is_under(module: str, package: str) -> bool:
    return module == package or module.startswith(f"{package}.")


def _refusal(importer: str, imported: str) -> str | None:
    """Why `importer` may not import `imported`, both dotted; None when it may."""
    if not _is_under(imported, "src") or _is_under(importer, "src.main"):
        return None
    if _is_under(imported, "src.main"):
        allowed = _is_under(imported, "src.main.config")
        return None if allowed else "only the settings of src.main are shared"
    owner, target = importer.split(".")[1], imported.split(".")[1]
    if target in (owner, "core"):
        return None
    if owner == "core":
        return "src.core knows no domain module"
    if _is_under(importer, f"src.{owner}.auth") and _is_under(
        imported, f"src.{target}.auth"
    ):
        return "a realm is built on src.core.auth, not on another realm"
    offered = (*OFFERED_BY_ANY, *OFFERED.get(target, ()))
    if any(_is_under(imported, f"src.{target}.{name}") for name in offered):
        return None
    return f"internal to src.{target}"


def _imported_modules(tree: ast.AST, package: str) -> Iterator[str]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            # `from src.user import repositories` names a module by its last part.
            yield from (f"{base}.{alias.name}" for alias in node.names)


def _refusals() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in sorted((ROOT / "src").rglob("*.py")):
        parts = path.relative_to(ROOT).with_suffix("").parts
        importer = ".".join(parts).removesuffix(".__init__")
        for imported in _imported_modules(
            ast.parse(path.read_text(encoding="utf-8")), ".".join(parts[:-1])
        ):
            if reason := _refusal(importer, imported):
                found.setdefault(importer, set()).add(f"{imported}: {reason}")
    return found


def test_imports_go_one_way() -> None:
    unexpected = {
        importer: sorted(refusals)
        for importer, refusals in _refusals().items()
        if importer not in CORE_EXCEPTIONS
    }

    assert unexpected == {}


def test_every_exception_is_still_needed() -> None:
    assert CORE_EXCEPTIONS.keys() <= _refusals().keys()


@pytest.mark.parametrize(
    ("importer", "source"),
    [
        ("src.core.services", "from src.user.models import User"),
        ("src.core.services", "from src.main.web import get_application"),
        ("src.shop.services", "from src.user.repositories import UserRepository"),
        ("src.shop.services", "from src.user import repositories"),
        ("src.shop.services", "import src.user.auth.usecases.login"),
        ("src.shop.services", "from ..user import schemas"),
        ("src.shop.services", "def f():\n    from src.user.services import A"),
        ("src.staff.auth.dependencies", "from src.user.auth.dependencies import a"),
    ],
)
def test_a_wrong_import_is_refused(importer: str, source: str) -> None:
    package = importer.rpartition(".")[0]

    [imported] = _imported_modules(ast.parse(source), package)

    assert _refusal(importer, imported)


@pytest.mark.parametrize(
    ("importer", "imported"),
    [
        ("src.core.http.dependencies", "src.main.config.config"),
        ("src.shop.models", "src.user.models.User"),
        ("src.shop.routers", "src.user.auth.dependencies.get_current_user"),
        ("src.shop.policies", "src.user.auth.permissions.enum.Permission"),
        ("src.shop.usecases.create", "src.event_log.actor.Actor"),
        ("src.shop.tasks", "taskiq_worker.broker.broker"),
        ("src.main.presentation", "src.user.routers"),
    ],
)
def test_a_right_import_passes(importer: str, imported: str) -> None:
    assert _refusal(importer, imported) is None
