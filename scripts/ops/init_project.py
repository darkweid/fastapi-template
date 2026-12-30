"""Turns a fresh copy of the template into a named project: compose project,
container, image, volume and network names, the pinned IPv6 subnet and, on
request, the IPv4 one with the values that move with them, and a `.env` with
generated secrets.

Runs once, on the host, before the virtualenv exists: standard library only,
and syntax the macOS system python3 (3.9) still reads."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess  # nosec B404
import sys
import tempfile
from typing import Union

try:
    from scripts.ops import check_env
except ModuleNotFoundError:
    # Started by path, as make does: only this directory is importable then.
    import check_env  # type: ignore[no-redef]

Network = Union[ipaddress.IPv4Network, ipaddress.IPv6Network]

DEFAULT_SUBNET = ipaddress.IPv4Network("172.30.0.0/24")
SLUG_PATTERN = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
SLUG_MIN_LENGTH = 2
SLUG_MAX_LENGTH = 30
SUBNET_PREFIX_LENGTH = 24
PRIVATE_IPV4_RANGES = tuple(
    ipaddress.IPv4Network(network)
    for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
# docker0 takes this range on every Docker host; a project network inside it
# fails to start or shadows the default bridge.
DOCKER_DEFAULT_BRIDGE = ipaddress.IPv4Network("172.17.0.0/16")
# Inside double quotes compose's dotenv reader interpolates `$`, and a quote or
# a backslash ends or escapes the value; a backtick is refused with them so the
# value is inert in a shell as well. Control characters and Unicode line
# breaks are caught by isprintable().
FORBIDDEN_TITLE_CHARACTERS = re.compile(r'["\\$`]')

COMPOSE_FILE = "infra/docker-compose.yml"
ENV_EXAMPLE_FILE = ".env.example"
NAME_PREFIX = "template-"
# How many `template-` names each file carries today. A different count means
# the template moved on without this script; renaming the rest would leave one
# container, image or volume colliding with every other fork on the host.
NAME_PREFIX_COUNTS = {
    COMPOSE_FILE: 17,
    "infra/docker-compose.override.yml": 4,
    "infra/docker-compose.test.yml": 3,
    "infra/deploy/deploy.sh": 1,
    "Makefile": 1,
    ".github/dependabot.yml": 1,
}
# Files holding an address of the default subnets: the network itself, the
# TRUST_PROXY_HOSTS default and its example, and the gateway nginx denies on
# the probes. They move together (see the comment on app-network in compose).
SUBNET_ADDRESS_COUNTS = {
    COMPOSE_FILE: 3,
    "src/main/config.py": 1,
    ENV_EXAMPLE_FILE: 3,
    "infra/nginx/proxy.inc": 1,
}
IPV6_ADDRESS_COUNTS = {
    COMPOSE_FILE: 3,
    "src/main/config.py": 1,
    ENV_EXAMPLE_FILE: 3,
    "infra/nginx/proxy.inc": 1,
}
# Only the Docker name: the compose key `app-network` is what services, tests
# and docs refer to, and it never leaves the project.
NETWORK_NAME_LINE = "    name: app-network\n"
PROJECT_NAME_LINE = re.compile(r"^PROJECT_NAME=.*$", re.MULTILINE)
# The three addresses of the default subnet, never a prefix of a longer one
# (172.30.0.1 is a prefix of 172.30.0.128).
DEFAULT_SUBNET_ADDRESS = re.compile(
    r"(?<![\d.])172\.30\.0\.(?:(?P<subnet>0/24)|(?P<range>128/25)|1)(?![\d./])"
)
DEFAULT_IPV6_ADDRESS = re.compile(
    r"fd2b:584c:9394:(?:(?P<subnet>:/64)|(?P<range>0:8000::/65)|:1)(?![\da-f:./])"
)
# Signing secrets, distinct per purpose (docs/readme/bootstrap.md, "Signing
# secrets"). Matched by suffix, so the keys a new realm adds to .env.example
# are generated without touching this script.
SECRET_KEY_SUFFIX = "_SECRET_KEY"  # nosec B105
# token_urlsafe is ASCII, which DOCS_PASSWORD needs (HTTP Basic reaches FastAPI
# as ASCII), and 32 bytes encode to 43 characters, above SECRET_MIN_LENGTH.
PASSWORD_KEYS = ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "DOCS_PASSWORD")
SECRET_BYTES = 48
PASSWORD_BYTES = 32
EDITED_FILES = tuple(
    sorted({*NAME_PREFIX_COUNTS, *SUBNET_ADDRESS_COUNTS, *IPV6_ADDRESS_COUNTS})
)


class InitError(Exception):
    """A refusal the user can act on; main() prints it and exits 1."""


def validate_name(name: str) -> str:
    # The pattern alone accepts a single letter, hence the separate minimum.
    if (
        not SLUG_PATTERN.match(name)
        or not SLUG_MIN_LENGTH <= len(name) <= SLUG_MAX_LENGTH
    ):
        raise InitError(
            f"NAME must be {SLUG_MIN_LENGTH}-{SLUG_MAX_LENGTH} characters of lowercase "
            f"letters, digits and single inner hyphens, starting with a letter: {name!r}"
        )
    if "template" in name:
        raise InitError(
            "NAME must not contain 'template': the already-initialized check "
            "looks for the template's own name"
        )
    return name


def parse_subnet(text: str | None) -> ipaddress.IPv4Network:
    if not text:
        return DEFAULT_SUBNET
    try:
        subnet = ipaddress.ip_network(text, strict=True)
    except ValueError as error:
        raise InitError(
            f"SUBNET is not a network address: {text!r} ({error})"
        ) from None
    if (
        not isinstance(subnet, ipaddress.IPv4Network)
        or subnet.prefixlen != SUBNET_PREFIX_LENGTH
    ):
        raise InitError(f"SUBNET must be an IPv4 /{SUBNET_PREFIX_LENGTH}: {text!r}")
    if not any(subnet.subnet_of(private) for private in PRIVATE_IPV4_RANGES):
        raise InitError(
            f"SUBNET must be private (10/8, 172.16/12, 192.168/16): {text!r}"
        )
    if subnet.subnet_of(DOCKER_DEFAULT_BRIDGE):
        raise InitError(f"SUBNET overlaps docker0 ({DOCKER_DEFAULT_BRIDGE}): {text!r}")
    return subnet


def validate_title(title: str | None) -> str | None:
    if not title:
        return None
    if (
        FORBIDDEN_TITLE_CHARACTERS.search(title)
        or not title.isprintable()
        or not title.strip()
    ):
        raise InitError(
            'TITLE may not be blank or contain ", \\, $, ` or non-printable '
            "characters"
        )
    return title


@dataclass(frozen=True)
class Options:
    name: str
    title: str | None
    subnet: ipaddress.IPv4Network
    dry_run: bool


def ipv6_subnet(name: str) -> ipaddress.IPv6Network:
    """A private /64 of the project's own. Docker refuses two networks on one
    subnet, so it comes from the name, which already differs on a shared host."""
    prefix = b"\xfd" + hashlib.sha256(name.encode()).digest()[:5]
    return ipaddress.IPv6Network((prefix.ljust(16, b"\0"), 64))


def gateway_address(subnet: Network) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    return subnet.network_address + 1


def trusted_proxy_range(subnet: Network) -> Network:
    """The upper half of the subnet: where compose hands out container
    addresses, the gateway left outside it."""
    _, upper = subnet.subnets()
    return upper


def _replace_counted(path: str, text: str, old: str, new: str, expected: int) -> str:
    found = text.count(old)
    if found != expected:
        raise InitError(
            f"{path}: expected {expected} occurrence(s) of {old.strip()!r}, "
            f"found {found}; update scripts/ops/init_project.py before running it"
        )
    return text.replace(old, new)


def _move_subnet(
    path: str, text: str, default: re.Pattern[str], subnet: Network, expected: int
) -> str:
    replacements = {
        "subnet": str(subnet),
        "range": str(trusted_proxy_range(subnet)),
        None: str(gateway_address(subnet)),
    }
    moved, found = default.subn(lambda match: replacements[match.lastgroup], text)
    if found != expected:
        raise InitError(
            f"{path}: expected {expected} IPv{subnet.version} address(es) of the "
            f"default subnet, found {found}; update scripts/ops/init_project.py "
            "before running it"
        )
    return moved


def plan_edits(root: Path, options: Options) -> dict[str, str]:
    """Computes every edit before any write, so a drifted file aborts the run
    with the tree untouched.

    Returns the new text of each file whose text changes, keyed by its path
    relative to `root`."""
    planned: dict[str, str] = {}
    for path in EDITED_FILES:
        try:
            original = (root / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            raise InitError(f"{path}: cannot be read ({error})") from None
        text = original
        # `fastapi-template` holds no `template-`, so this leaves the project
        # name to its own counted replacement below.
        if path in NAME_PREFIX_COUNTS:
            text = _replace_counted(
                path, text, NAME_PREFIX, f"{options.name}-", NAME_PREFIX_COUNTS[path]
            )
        if path == COMPOSE_FILE:
            # The surrounding newlines keep any indented `name:` from matching.
            text = _replace_counted(
                path,
                text,
                f"\nname: {check_env.TEMPLATE_PROJECT_NAME}\n",
                f"\nname: {options.name}\n",
                1,
            )
            text = _replace_counted(
                path, text, NETWORK_NAME_LINE, f"    name: {options.name}-network\n", 1
            )
        if path in SUBNET_ADDRESS_COUNTS and options.subnet != DEFAULT_SUBNET:
            text = _move_subnet(
                path,
                text,
                DEFAULT_SUBNET_ADDRESS,
                options.subnet,
                SUBNET_ADDRESS_COUNTS[path],
            )
        if path in IPV6_ADDRESS_COUNTS:
            text = _move_subnet(
                path,
                text,
                DEFAULT_IPV6_ADDRESS,
                ipv6_subnet(options.name),
                IPV6_ADDRESS_COUNTS[path],
            )
        if path == ENV_EXAMPLE_FILE:
            for key in check_env.TOKEN_NAME_KEYS:
                text = _replace_counted(
                    path,
                    text,
                    f"\n{key}={check_env.TEMPLATE_PROJECT_NAME}\n",
                    f"\n{key}={options.name}\n",
                    1,
                )
        if path == ENV_EXAMPLE_FILE and options.title is not None:
            # A literal replacement only because validate_title rejected `\`.
            text, found = PROJECT_NAME_LINE.subn(
                f'PROJECT_NAME="{options.title}"', text
            )
            if found != 1:
                raise InitError(
                    f"{path}: expected one PROJECT_NAME line, found {found}"
                )
        if text != original:
            planned[path] = text
    return planned


def build_env(example_text: str) -> str:
    """Fills the secrets and passwords of an (already edited) .env.example and
    keeps every other line, so check_env.py finds each example key in .env."""
    lines = []
    for line in example_text.splitlines(keepends=True):
        key, separator, _ = line.partition("=")
        key = key.strip()
        if not separator or key.startswith("#"):
            lines.append(line)
        elif key.endswith(SECRET_KEY_SUFFIX):
            lines.append(f"{key}={secrets.token_urlsafe(SECRET_BYTES)}\n")
        elif key in PASSWORD_KEYS:
            lines.append(f"{key}={secrets.token_urlsafe(PASSWORD_BYTES)}\n")
        else:
            lines.append(line)
    return "".join(lines)


def pending_before_deploy(example_text: str, env_text: str) -> tuple[str, ...]:
    """The problems check_env.py would report for this .env, in its own words."""
    example = check_env.parse_raw_text(example_text)
    raw_env = check_env.parse_raw_text(env_text)
    return (
        *check_env.collect_quoting_problems(raw_env),
        *check_env.collect_problems(
            check_env.parse_values(example), check_env.parse_values(raw_env)
        ),
    )


def env_hints(options: Options) -> tuple[str, ...]:
    """The lines an existing .env, which the run never touches, needs by hand."""
    hints = [f"{key}={options.name}" for key in check_env.TOKEN_NAME_KEYS]
    if options.title is not None:
        hints.append(f'PROJECT_NAME="{options.title}"')
    ranges = (
        trusted_proxy_range(options.subnet),
        trusted_proxy_range(ipv6_subnet(options.name)),
    )
    hints.append(f'TRUST_PROXY_HOSTS=["127.0.0.1","::1","{ranges[0]}","{ranges[1]}"]')
    return tuple(hints)


ENV_FILE = ".env"
ENV_FILE_MODE = 0o600
REPO_ROOT = Path(__file__).resolve().parents[2]
MANUAL_STEPS = (
    "If a stack of this checkout ever ran: `docker compose -p fastapi-template "
    "-f infra/docker-compose.yml down` (the old project name) and "
    "`docker network rm app-network` (the old network holds the subnet, so the "
    'next `make run` fails with "Pool overlaps"), then drop the template-* '
    "volumes if nothing in them matters.",
    "README badges and links point at darkweid/fastapi-template: swap or delete them.",
    "LICENSE: replace the copyright holder, or delete it for a private project.",
    "infra/ansible/roles/*/meta/main.yml carry `author: fastapi-template`.",
    "Review the diff (`git diff`) and commit it.",
)


@dataclass(frozen=True)
class Report:
    edited: tuple[str, ...]
    env_created: bool
    env_exists: bool
    pending: tuple[str, ...]
    env_hints: tuple[str, ...]
    dry_run: bool


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(  # noqa: S603  # nosec B603 B607
            ["git", "-C", str(root), *args],  # noqa: S607
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        raise InitError(f"cannot run git ({error}); install git first") from None


def _ensure_can_run(root: Path) -> None:
    inside = _git(root, "rev-parse", "--show-toplevel")
    if (
        inside.returncode != 0
        or Path(inside.stdout.strip()).resolve() != root.resolve()
    ):
        raise InitError(
            f"{root} is not the root of a git work tree; run this from a clone"
        )
    try:
        compose = (root / COMPOSE_FILE).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise InitError(f"{COMPOSE_FILE}: cannot be read ({error})") from None
    if f"\nname: {check_env.TEMPLATE_PROJECT_NAME}\n" not in compose:
        raise InitError(
            f"already initialized: {COMPOSE_FILE} no longer names the project "
            f"{check_env.TEMPLATE_PROJECT_NAME}"
        )
    # .env is gitignored, so --untracked-files=no never reports it and an
    # existing one never blocks the run.
    dirty = _git(
        root, "status", "--porcelain", "--untracked-files=no", "--", *EDITED_FILES
    )
    if dirty.returncode != 0:
        raise InitError(f"git status failed: {dirty.stderr.strip()}")
    if dirty.stdout.strip():
        raise InitError(
            "commit or stash the uncommitted changes in the files this edits first:\n"
            + dirty.stdout.rstrip()
        )
    # A dangling symlink reads as absent, and writing through any symlink puts
    # the secrets wherever it points.
    if (root / ENV_FILE).is_symlink():
        raise InitError(f"{ENV_FILE} is a symlink; replace it with a file or remove it")


def _replace_file(target: Path, text: str) -> None:
    """Swaps the file in one rename, so a failure leaves either the old text or
    the new one, never half of it; the mode (deploy.sh is executable) is kept."""
    descriptor, temporary = tempfile.mkstemp(
        dir=target.parent, prefix=f".{target.name}.", suffix=".init-project"
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
        shutil.copymode(target, temporary)
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def _create_env(path: Path, text: str) -> None:
    # O_EXCL fails rather than follow a symlink or overwrite a file that
    # appeared since the check.
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, ENV_FILE_MODE)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(text)
    except BaseException:
        # A truncated .env left in place would read as the developer's own on
        # the next run and never be regenerated.
        path.unlink(missing_ok=True)
        raise


def _write(root: Path, planned: dict[str, str], env_text: str | None) -> None:
    """The compose file goes last: its project name is the initialized marker,
    so a run that fails before it can be reset and run again."""
    order = sorted(planned, key=lambda path: path == COMPOSE_FILE)
    written: list[str] = []
    env_created = False
    try:
        for path in order:
            if path == COMPOSE_FILE and env_text is not None:
                _create_env(root / ENV_FILE, env_text)
                env_created = True
            _replace_file(root / path, planned[path])
            written.append(path)
    except OSError as error:
        # .env is untracked, so `git checkout` would not undo it.
        if env_created:
            (root / ENV_FILE).unlink(missing_ok=True)
        restore = " ".join(written) or "(nothing written yet)"
        raise InitError(
            f"writing failed ({error}); undo the partial run with "
            f"`git checkout -- {restore}` and run it again"
        ) from None


def run(root: Path, options: Options) -> Report:
    _ensure_can_run(root)
    planned = plan_edits(root, options)
    env_exists = (root / ENV_FILE).exists()
    example_text = planned.get(
        ENV_EXAMPLE_FILE, (root / ENV_EXAMPLE_FILE).read_text(encoding="utf-8")
    )
    env_text = build_env(example_text)
    if not options.dry_run:
        _write(root, planned, None if env_exists else env_text)
    return Report(
        edited=tuple(sorted(planned)),
        env_created=not env_exists and not options.dry_run,
        env_exists=env_exists,
        # An existing .env was not written by this run; its values are unknown.
        pending=() if env_exists else pending_before_deploy(example_text, env_text),
        env_hints=env_hints(options) if env_exists else (),
        dry_run=options.dry_run,
    )


def format_report(report: Report) -> str:
    verb = "Would edit" if report.dry_run else "Edited"
    lines = [f"{verb}:", *(f"  {path}" for path in report.edited)]
    if report.env_exists:
        lines.append(f"{ENV_FILE} already exists and was left alone.")
        if report.env_hints:
            lines.append("Copy these values into it:")
            lines.extend(f"  {hint}" for hint in report.env_hints)
    else:
        created = "Would create" if report.dry_run else "Created"
        lines.append(f"{created} {ENV_FILE} with generated secrets and passwords.")
    if report.pending:
        lines.append(f"The first deploy refuses {ENV_FILE} until these are set:")
        lines.extend(f"  {item}" for item in report.pending)
    lines.append("Left to do by hand:")
    lines.extend(f"  - {step}" for step in MANUAL_STEPS)
    return "\n".join(lines)


def _parse_arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--title")
    parser.add_argument("--subnet")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--root", type=Path, default=REPO_ROOT)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    arguments = _parse_arguments(argv)
    try:
        options = Options(
            name=validate_name(arguments.name),
            title=validate_title(arguments.title),
            subnet=parse_subnet(arguments.subnet),
            dry_run=arguments.dry_run,
        )
        report = run(arguments.root, options)
    except InitError as error:
        print(f"init-project: {error}", file=sys.stderr)
        return 1
    print(format_report(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
