import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any

from scripts.ops.init_project import build_env

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REGISTRY = "ghcr.io/acme/shop"
CHECKOUT = (
    "infra/deploy/deploy.sh",
    "infra/docker-compose.yml",
    "infra/redis.conf",
    "infra/nginx/entrypoint.sh",
    "infra/resources/stage/compose.yml",
    "infra/resources/stage/postgres/sizing.conf",
    "scripts/ops/check_env.py",
    ".env.example",
    ".env.backup.example",
)
# macOS has no flock(1). This one takes the same kernel lock on the same descriptor.
FLOCK = """
import fcntl, sys, time
*options, fd = sys.argv[1:]
deadline = time.monotonic() + (0 if options == ["-n"] else float(options[1]))
while True:
    try:
        fcntl.flock(int(fd), fcntl.LOCK_EX | fcntl.LOCK_NB)
        sys.exit(0)
    except BlockingIOError:
        if time.monotonic() >= deadline:
            sys.exit(1)
        time.sleep(0.05)
"""
# macOS has no /proc and another stat(1). This one asks the kernel the same question.
STAT = """
import os, sys
path = sys.argv[-1]
fd = path.removeprefix("/proc/self/fd/")
try:
    found = os.stat(path if fd == path else int(fd))
except (OSError, ValueError):
    sys.exit(1)
print(f"{found.st_dev}:{found.st_ino}")
"""


def deployable_env() -> str:
    text = build_env((PROJECT_ROOT / ".env.example").read_text(encoding="utf-8"))
    for example, real in (
        ("RESOURCE_PROFILE=", "RESOURCE_PROFILE=stage"),
        ("EMAIL_FROM_NAME=string", "EMAIL_FROM_NAME=Shop"),
        ("fastapi-template", "shop"),
        ("-not-real", "-of-this-box"),
        ("localhost", "shop.example.com"),
        ("@gmail.com", "@shop.example.com"),
    ):
        text = text.replace(example, real)
    return text


class DeployBox:
    """A server's checkout with the real deploy.sh, in front of a fake Docker."""

    def __init__(self, root: Path) -> None:
        self.root = root / "checkout"
        self.stubs = root / "stubs"
        self.state_file = root / "state.json"
        for name in CHECKOUT:
            (self.root / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(PROJECT_ROOT / name, self.root / name)
        (self.root / ".env").write_text(deployable_env())
        self.stubs.mkdir()
        self.stub("docker", python=PROJECT_ROOT / "tests/helpers/fake_docker.py")
        self.stub("python3", f'exec "{sys.executable}" -IS "$@"')
        self.stub("sleep", "exit 0")
        self.stub("timeout", 'shift; exec "$@"')
        if shutil.which("flock") is None:
            (root / "flock.py").write_text(FLOCK)
            self.stub("flock", python=root / "flock.py")
        if not Path("/proc/self/fd").exists():
            (root / "stat.py").write_text(STAT)
            self.stub("stat", python=root / "stat.py")
        self.write(
            {
                "containers": [],
                "tags": {},
                "registry": {},
                "next_build": "",
                "builds": 0,
                "old": [],
                "health": {},
                "starts": {},
                "outdated": [],
                "revision": "",
                "head": "rev1",
                "migration_ok": True,
                "nginx_config_ok": True,
                "routing": ["app"],
                "retired": [],
                "served": False,
                "created": 0,
                "backup": [],
                "events": [],
                "started": [],
                "calls": [],
                "violations": [],
            }
        )

    def stub(self, name: str, body: str = "", python: Path | None = None) -> None:
        text = f"#!/bin/sh\n{body}\n"
        if python is not None:
            text = f"#!{sys.executable} -IS\n{python.read_text()}"
        (self.stubs / name).write_text(text)
        (self.stubs / name).chmod(0o755)

    def continue_from(self, other: DeployBox) -> None:
        shutil.copy(other.state_file, self.state_file)
        for volume in ("nginx-upstream", "postgres-data"):
            shutil.copytree(
                other.state_file.parent / volume, self.state_file.parent / volume
            )

    def make_cluster(self) -> None:
        """An initialised PGDATA, where this checkout's compose file puts it."""
        compose = (self.root / "infra/docker-compose.yml").read_text()
        [pgdata] = re.findall(r"PGDATA: /var/lib/postgresql/(\S+)", compose)
        version = self.state_file.parent / "postgres-data" / pgdata / "PG_VERSION"
        version.parent.mkdir(parents=True, exist_ok=True)
        version.touch()

    def set_env(self, key: str, value: str) -> None:
        env = (self.root / ".env").read_text()
        changed = re.sub(f"^{key}=.*$", f"{key}={value}", env, flags=re.M)
        (self.root / ".env").write_text(changed)

    @property
    def state(self) -> dict[str, Any]:
        loaded: dict[str, Any] = json.loads(self.state_file.read_text())
        return loaded

    def write(self, state: dict[str, Any]) -> None:
        self.state_file.write_text(json.dumps(state))

    def set(self, **changes: Any) -> None:
        self.write({**self.state, **changes})

    def plan(self, kind: str, on: str, nth: int = 1, **event: Any) -> None:
        """`fail`, `kill` the deploy or `start` a command at the nth matching call."""
        events = [*self.state["events"], {"kind": kind, "on": on, "nth": nth, **event}]
        self.set(events=events)

    def switch_backups_on(self) -> None:
        self.set_env("BACKUP_ENABLED", "on")
        backup_env = (self.root / ".env.backup.example").read_text()
        # One value every required key accepts, the passphrase included.
        backup_env = re.sub(r"^(\w+)=.*$", rf"\1={'a1' * 32}", backup_env, flags=re.M)
        (self.root / ".env.backup").write_text(backup_env)

    def health(self, version: str, service: str, *results: str) -> None:
        self.set(health={**self.state["health"], f"{version}/{service}": results})

    def env(self, **extra: str) -> dict[str, str]:
        return {
            "PATH": f"{self.stubs}:/usr/bin:/bin",
            "FAKE_DOCKER_STATE": str(self.state_file),
            **extra,
        }

    def deploy(
        self, version: str, build: bool = False
    ) -> subprocess.CompletedProcess[str]:
        """Deploys a version CI pushed, or one built on the box."""
        env = {}
        if build:
            self.set(next_build=version)
        else:
            ref = f"{REGISTRY}:sha-{version}"
            self.set(registry={**self.state["registry"], ref: version})
            env = {"BUILD": "0", "APP_IMAGE": ref}
        return self.run(["bash", "infra/deploy/deploy.sh"], **env)

    def run(self, argv: list[str], **env: str) -> subprocess.CompletedProcess[str]:
        self.set(calls=[], started=[])
        return subprocess.run(
            argv,
            cwd=self.root,
            env=self.env(**env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
            timeout=120,
            # A planned kill takes the whole process group.
            start_new_session=True,
        )

    def ids(self, service: str) -> list[str]:
        return [c["id"] for c in self.state["containers"] if c["service"] == service]

    def versions(self) -> dict[str, list[str]]:
        """The image each app, worker and scheduler container runs."""
        running: dict[str, list[str]] = {"app": [], "worker": [], "scheduler": []}
        for c in self.state["containers"]:
            if c["service"] in running and not c["one_off"]:
                running[c["service"]].append(c["image"])
        return running

    def position(self, text: str) -> int:
        return next(i for i, call in enumerate(self.state["calls"]) if text in call)
