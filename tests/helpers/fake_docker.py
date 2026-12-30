"""
A stateful `docker` for the deploy tests: containers, image tags, the nginx routing
and the database revision live in $FAKE_DOCKER_STATE, and every call changes them the
way Docker and compose would.

An image whose last tag moves away is gone at once, as in the containerd image store
of Docker 29. A command it does not know, a request nobody could have answered and
a container stopped under nginx land in `violations`.

An image id is the version it holds. A build with attestations adds the number of the
build, since those record its time; compose compares only what the image holds.
"""

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
from typing import Any

STATE_FILE = Path(os.environ["FAKE_DOCKER_STATE"])
UPSTREAM_DIR = STATE_FILE.parent / "nginx-upstream"
POSTGRES_DIR = STATE_FILE.parent / "postgres-data"
PROJECT = "shop"
RUNS_APP_IMAGE = ("app", "worker", "scheduler")
APP_PORT = "8001"
REFUSED_BY_REDIS = "no-such-directive"
STANZA_READY = "touch /var/lib/postgresql/pgbackrest/state/stanza-ready"

state: dict[str, Any] = json.loads(STATE_FILE.read_text())


class Failed(Exception):
    pass


def violation(text: str) -> None:
    state["violations"].append(text)


def containers(service: str, one_off: bool = False) -> list[dict[str, Any]]:
    return [
        c
        for c in state["containers"]
        if c["service"] == service and (one_off or not c["one_off"])
    ]


def by_id(container: str) -> dict[str, Any]:
    for c in state["containers"]:
        if container in (c["id"], c["name"]):
            return c
    raise Failed(f"No such container: {container}")


def image_id(ref: str) -> str:
    if ref in state["tags"]:
        return str(state["tags"][ref])
    if ref in state["tags"].values():
        return ref
    raise Failed(f"No such image: {ref}")


def version(image: str) -> str:
    return image.split("@")[0]


def health(c: dict[str, Any], final: bool = False) -> str:
    """One healthcheck result per look, the last one forever."""
    script = c["health"]
    if final:
        del script[:-1]
    return str(script.pop(0) if len(script) > 1 else script[0])


def create(service: str, name: str = "") -> None:
    ref = os.environ["APP_IMAGE"] if service in RUNS_APP_IMAGE else service
    image = image_id(ref) if service in RUNS_APP_IMAGE else service
    if service in RUNS_APP_IMAGE and state["revision"] != state["head"]:
        violation(f"{service} started before the migrations")
    numbers = {c["name"].rsplit("-", 1)[1] for c in containers(service)}
    number = next(str(n) for n in range(1, 10) if str(n) not in numbers)
    state["created"] += 1
    conf = Path("infra/redis.conf").read_text()
    crashes = service == "redis" and REFUSED_BY_REDIS in conf
    state["containers"].append(
        {
            "id": f"c{state['created']}",
            "name": name or f"{PROJECT}-{service}-{number}",
            "service": service,
            "ref": ref,
            "image": image,
            "status": (
                "exited" if crashes else state["starts"].get(service, "running")
            ),
            "health": list(
                state["health"].get(f"{version(image)}/{service}", ["healthy"])
            ),
            "one_off": bool(name),
            "redis_conf": conf,
        }
    )
    if service == "nginx":
        start_nginx()
    elif service == "postgres":
        (pgdata() / "PG_VERSION").parent.mkdir(parents=True, exist_ok=True)
        (pgdata() / "PG_VERSION").touch()
    elif service == "backup":
        state["backup"].append("sidecar")


def pgdata() -> Path:
    compose_file = Path("infra/docker-compose.yml").read_text()
    [path] = re.findall(r"PGDATA: /var/lib/postgresql/(\S+)", compose_file)
    return POSTGRES_DIR / path


def start_nginx() -> None:
    """Runs the shipped entrypoint, which decides what a starting nginx routes to."""
    script = Path("infra/nginx/entrypoint.sh").read_text()
    script = script.replace('exec /docker-entrypoint.sh "$@"', "")
    names = " ".join(["app", *(c["name"] for c in containers("app"))])
    getent = f'getent() {{ case " {names} " in *" $2 "*) ;; *) return 2 ;; esac; }}\n'
    in_nginx(getent + script)
    state["routing"] = routed_names()


def in_nginx(script: str, *args: str) -> None:
    UPSTREAM_DIR.mkdir(exist_ok=True)
    subprocess.run(
        [
            "/bin/sh",
            "-c",
            script.replace("/etc/nginx/upstream", str(UPSTREAM_DIR)),
            *args,
        ],
        check=True,
        env={**os.environ, "APP_BACKEND_PORT": APP_PORT},
    )


def routed_names(suffix: str = "inc") -> list[str]:
    lines = (UPSTREAM_DIR / f"app_upstream.{suffix}").read_text().splitlines()
    return [line.split()[1].split(":")[0] for line in lines]


def remove(c: dict[str, Any]) -> None:
    state["containers"].remove(c)


def stop(c: dict[str, Any]) -> None:
    for retired in state["retired"]:
        if c["name"] in retired["names"]:
            violation(f"{c['name']} stopped under a retired nginx worker")
    c["status"] = "exited"


def compose(argv: list[str]) -> None:
    args = list(argv)
    while args[0].startswith("-"):
        args = args[2:]
    command, args = args[0], args[1:]
    flags = [a for a in args if a.startswith("-")]
    names = [a for a in args if not a.startswith("-")]
    if command == "ps":
        listed = names if names else [c["service"] for c in state["containers"]]
        for service in dict.fromkeys(listed):
            for c in containers(service, one_off="-a" in flags):
                if "-a" in flags or c["status"] == "running":
                    print(c["id"])
    elif command == "rm":
        for service in names:
            for c in containers(service):
                if "-sf" in flags or c["status"] == "exited":
                    remove(c)
    elif command == "build":
        if names == ["app-builder"]:
            built = state["next_build"]
            if os.environ.get("BUILDX_NO_DEFAULT_ATTESTATIONS") != "1":
                state["builds"] += 1
                built = f"{built}@{state['builds']}"
            state["tags"][os.environ["APP_IMAGE"]] = built
    elif command == "pull":
        ref = os.environ["APP_IMAGE"]
        if ref not in state["registry"]:
            raise Failed(f"manifest unknown: {ref}")
        state["tags"][ref] = state["registry"][ref]
    elif command == "run":
        run_one_off([a for a in args if a not in ("--rm", "--no-deps")])
    elif command == "exec":
        execute([a for a in args if a != "-T"])
    elif command == "up":
        up(args)
    else:
        raise NotImplementedError


def run_one_off(args: list[str]) -> None:
    if args == ["nginx", "nginx", "-t"]:
        if not state["nginx_config_ok"]:
            raise Failed("nginx: configuration file test failed")
    elif args == ["app", "alembic", "upgrade", "head"]:
        image_id(os.environ["APP_IMAGE"])
        if not state["migration_ok"]:
            raise Failed("alembic: migration failed")
        state["revision"] = state["head"]
        state["backup"].append("migrations")
    elif args[:2] == ["-d", "--name"] and args[3:] == ["-v", "/data", "redis"]:
        create("redis", name=args[2])
    elif args[:-1] == ["-T", "-u", "postgres", "postgres", "sh", "-c"]:
        POSTGRES_DIR.mkdir(exist_ok=True)
        script = args[-1].replace("/var/lib/postgresql", str(POSTGRES_DIR))
        found = subprocess.run(
            ["/bin/sh", "-c", script],
            check=True,
            env={**os.environ, "PGDATA": str(pgdata())},
            stdout=subprocess.PIPE,
            text=True,
        )
        print(found.stdout.replace(str(POSTGRES_DIR), "/var/lib/postgresql"), end="")
    else:
        raise NotImplementedError


def up(args: list[str]) -> None:
    services = []
    scale: dict[str, int] = {}
    it = iter(args)
    for arg in it:
        if arg == "--scale":
            service, _, count = next(it).partition("=")
            scale[service] = int(count)
        elif not arg.startswith("-"):
            services.append(arg)
    for service in services:
        for c in containers(service):
            outdated = (
                service in state["outdated"]
                or service in RUNS_APP_IMAGE
                and (
                    c["ref"] != os.environ["APP_IMAGE"]
                    or version(c["image"]) != version(image_id(c["ref"]))
                )
            )
            if "--force-recreate" in args or (outdated and "--no-recreate" not in args):
                remove(c)
        while len(containers(service)) < scale.get(service, 1):
            create(service)
    if "--wait" in args:
        bad = [
            c["name"]
            for service in services
            for c in containers(service)
            if c["status"] != "running" or health(c, final=True) != "healthy"
        ]
        if bad:
            raise Failed(f"container {bad[0]} is unhealthy")


def execute(args: list[str]) -> None:
    if args[0] == "-u":
        args = args[2:]
    service, args = args[0], args[1:]
    running = [c for c in containers(service) if c["status"] == "running"]
    if not running:
        raise Failed(f'service "{service}" is not running')
    line = " ".join(args)
    if service == "redis" and line == "cat /etc/redis/redis.conf":
        sys.stdout.write(running[0]["redis_conf"])
    elif line == "nginx -s reload":
        if not all(routed_names() or [""]):
            raise Failed("nginx: [emerg] no servers are inside upstream")
        state["retired"].append({"names": resolve(state["routing"]), "looks": 2})
        state["routing"] = routed_names()
    elif service == "nginx" and "/proc/" in line:
        for retired in state["retired"]:
            retired["looks"] -= 1
        state["retired"] = [r for r in state["retired"] if r["looks"] > 0]
        if not state["retired"]:
            print("drained")
    elif service == "nginx" and args[:2] == ["sh", "-c"]:
        recorded = routed_names("applied")
        in_nginx(*args[2:])
        if routed_names("applied") not in (recorded, state["routing"]):
            violation("recorded a routing nginx has not loaded")
    elif service == "postgres" and "alembic_version" in line:
        print(state["revision"])
    elif service == "postgres" and "pgbackrest/log" in line:
        state["backup"].append("directories")
    elif service == "postgres" and "stanza-create" in line:
        state["backup"].append("stanza")
    elif service == "postgres" and line == STANZA_READY:
        state["backup"].append("marker")
    elif service == "postgres" and line.endswith("pgbackrest --stanza=main check"):
        state["backup"].append("check")
    elif service == "postgres" and line.endswith("wait-archiver"):
        state["backup"].append("archiver")
    else:
        raise NotImplementedError


def resolve(names: list[str]) -> list[str]:
    """Docker's DNS: the service name is every running container of the service."""
    running = [c["name"] for c in containers("app") if c["status"] == "running"]
    return running if names == ["app"] else names


def check_serving() -> None:
    """Once an app has served, every container nginx routes to has to answer."""
    if not any(
        c["status"] == "running" for c in state["containers"] if c["service"] == "nginx"
    ):
        return
    healthy = {
        c["name"]
        for c in containers("app")
        if c["status"] == "running" and c["health"][0] == "healthy"
    }
    targets = resolve(state["routing"])
    answers = bool(targets) and set(targets) <= healthy
    if state["served"] and not answers:
        violation(f"nginx routes to {targets}, healthy are {sorted(healthy)}")
    state["served"] = state["served"] or answers


def render(template: str, c: dict[str, Any]) -> str:
    fields = {
        "{{if .State.Health}}{{.State.Health.Status}}{{end}}": lambda: health(c),
        "{{.State.Status}}": lambda: c["status"],
        "{{.RestartCount}}": lambda: "0",
        "{{.Name}}": lambda: "/" + c["name"],
        "{{.Image}}": lambda: c["image"],
        "{{.Config.Image}}": lambda: c["ref"],
        '{{index .Config.Labels "com.docker.compose.oneoff"}}': lambda: str(
            c["one_off"]
        ),
    }
    for field, value in fields.items():
        if field in template:
            template = template.replace(field, value())
    if "{{" in template:
        raise NotImplementedError
    return template


def image(args: list[str]) -> None:
    command, args = args[0], args[1:]
    if command == "inspect":
        found = image_id(args[-1])
        if "-f" in args:
            print(args[args.index("-f") + 1].replace("{{.Id}}", found))
    elif command == "ls":
        filters = [args[i + 1] for i, a in enumerate(args) if a == "--filter"]
        [reference] = [f[10:] for f in filters if f.startswith("reference=")]
        by_age = "until=168h" in filters
        for tag in state["tags"]:
            matches = tag.rsplit(":", 1)[0] == reference
            if matches and (tag in state["old"] or not by_age):
                print(tag)
    elif command == "rm":
        for tag in args:
            del state["tags"][tag]
    elif command == "prune":
        compose_file = Path("infra/docker-compose.yml").read_text()
        [project] = re.findall(r"^name: (\S+)$", compose_file, re.M)
        if f"label=com.docker.compose.project={project}" not in args:
            violation("pruned the images of other projects")
    else:
        raise NotImplementedError


def docker(argv: list[str]) -> None:
    command, args = argv[0], argv[1:]
    if command == "compose":
        compose(args)
    elif command == "inspect":
        print(render(args[1], by_id(args[2])))
    elif command == "stop":
        for name in args:
            stop(by_id(name))
    elif command == "rm":
        for name in args:
            if not name.startswith("-"):
                remove(by_id(name))
    elif command == "tag":
        state["tags"][args[1]] = image_id(args[0])
    elif command == "image":
        image(args)
    elif command == "logs":
        if by_id(args[-1])["service"] == "redis":
            print("*** FATAL CONFIG FILE ERROR ***\n>>> 'requirepass the-password'")
        else:
            print("app log line")
    elif command in ("builder", "login", "logout"):
        pass
    else:
        raise NotImplementedError


def due(kind: str, line: str) -> dict[str, Any] | None:
    """The planned event of this kind, on the nth call holding its text."""
    for event in state["events"]:
        if event["kind"] == kind and event["on"] in line:
            event["nth"] -= 1
            if event["nth"] == 0:
                return dict(event)
    return None


def main(argv: list[str]) -> int:
    line = " ".join(argv)
    state["calls"].append(line)
    status = 0
    fail, kill, start = (due(kind, line) for kind in ("fail", "kill", "start"))
    try:
        if fail:
            raise Failed("planned failure")
        docker(argv)
    except Failed as error:
        print(error, file=sys.stderr)
        status = fail.get("status", 1) if fail else 1
    except NotImplementedError:
        violation(f"unknown command: docker {line}")
        status = 64
    check_serving()
    if start:
        STATE_FILE.write_text(json.dumps(state))
        env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME")}
        result = subprocess.run(
            start["argv"],
            env={**env, "FAKE_DOCKER_STATE": str(STATE_FILE)},
            capture_output=True,
            text=True,
            check=False,
        )
        state.update(json.loads(STATE_FILE.read_text()))
        state["started"].append([result.returncode, result.stdout + result.stderr])
    STATE_FILE.write_text(json.dumps(state))
    if kill:
        os.killpg(os.getpgrp(), kill.get("signal", signal.SIGKILL))
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
