import configparser
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_SCRIPT = PROJECT_ROOT / "infra/deploy/deploy.sh"
NGINX_DIR = PROJECT_ROOT / "infra/nginx"


def _script() -> str:
    return DEPLOY_SCRIPT.read_text(encoding="utf-8")


def _compose_service(name: str) -> dict[str, Any]:
    compose = yaml.safe_load(
        (PROJECT_ROOT / "infra/docker-compose.yml").read_text(encoding="utf-8")
    )
    service: dict[str, Any] = compose["services"][name]
    return service


def _seconds(duration: str) -> int:
    match = re.fullmatch(r"(\d+)([sm])", duration)
    assert match is not None, duration
    return int(match.group(1)) * {"s": 1, "m": 60}[match.group(2)]


def _gunicorn_option(option: str) -> int:
    argv = shlex.split(_compose_service("app")["command"])
    return int(argv[argv.index(option) + 1])


def test_the_app_service_can_run_two_containers() -> None:
    """A fixed name or host port makes the second container of a roll fail to
    start."""
    app = _compose_service("app")

    assert "container_name" not in app
    assert "ports" not in app


def test_docker_waits_longer_than_gunicorn_drains() -> None:
    """Stopped sooner, docker kills the requests the deploy lets drain."""
    stop_grace = _seconds(_compose_service("app")["stop_grace_period"])

    assert stop_grace > _gunicorn_option("--graceful-timeout")


def test_postgres_gets_the_time_a_shutdown_checkpoint_takes() -> None:
    """Killed after Docker's default 10 seconds, it starts with crash recovery."""
    assert _seconds(_compose_service("postgres")["stop_grace_period"]) >= 120


def test_a_reload_lets_an_idle_client_reuse_its_connection() -> None:
    """Without the minimum, a worker the reload retires closes idle keepalive
    connections at once, under a client that may be sending its next request."""
    main_conf = (NGINX_DIR / "main.conf").read_text(encoding="utf-8")
    match = re.search(r"^keepalive_min_timeout (\d+)s;$", main_conf, re.M)
    drain = re.search(r"^NGINX_DRAIN_TIMEOUT_SECONDS=(\d+)$", _script(), re.M)
    assert match is not None and drain is not None

    assert 0 < int(match.group(1)) < int(drain.group(1))


def test_nginx_closes_idle_upstream_connections_before_the_app_does() -> None:
    """The other way round, the app can close a connection while nginx writes a
    request on it, which nginx cannot retry for a POST."""
    main_conf = (NGINX_DIR / "main.conf").read_text(encoding="utf-8")
    match = re.search(r"^\s*keepalive_timeout (\d+)s;$", main_conf, re.M)
    assert match is not None

    assert int(match.group(1)) < _gunicorn_option("--keep-alive")


def test_nginx_routes_to_the_upstream_file_the_deploy_rewrites() -> None:
    """deploy.sh writes the container names into /etc/nginx/upstream/app_upstream.inc;
    an upstream declared anywhere else would ignore them."""
    main_conf = (NGINX_DIR / "main.conf").read_text(encoding="utf-8")
    nginx = _compose_service("nginx")

    assert "include /etc/nginx/upstream/app_upstream.inc;" in main_conf
    assert "resolver 127.0.0.11" in main_conf
    assert nginx["entrypoint"] == ["sh", "/etc/nginx/conf.d/entrypoint.sh"]
    assert nginx["command"] == ["nginx", "-g", "daemon off;"]
    for name in ("app.conf", "tls.conf.example"):
        conf = (NGINX_DIR / name).read_text(encoding="utf-8")
        assert not re.search(r"^\s*upstream ", conf, re.M), name


def test_a_request_that_reached_the_app_is_never_sent_twice() -> None:
    proxy_inc = (NGINX_DIR / "proxy.inc").read_text(encoding="utf-8")
    match = re.search(r"^proxy_next_upstream ([^;]+);$", proxy_inc, re.M)
    assert match is not None

    assert "non_idempotent" not in match.group(1)


def test_nginx_mounts_its_configuration_as_a_directory() -> None:
    """`git checkout` replaces a changed file with a new inode and a single-file
    bind mount keeps the old one, so the deploy's reload served the previous
    configuration while the nginx -t pre-check passed the new one."""
    volumes = _compose_service("nginx")["volumes"]

    assert "./nginx:/etc/nginx/conf.d:ro" in volumes
    assert not [volume for volume in volumes if volume.startswith("./nginx/")]


def test_no_pipeline_is_cut_short_by_head() -> None:
    """Under pipefail the writer's SIGPIPE fails the pipeline, and errexit then
    aborts a deploy that finds two healthy app containers."""
    assert "| head" not in _script()


def test_generated_upstream_files_stay_outside_the_read_only_mount() -> None:
    """conf.d is mounted read-only; a file written there fails every start."""
    entrypoint = (NGINX_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    written = re.findall(r"/etc/nginx/[\w./]+", entrypoint + _script())

    assert "./nginx:/etc/nginx/conf.d:ro" in _compose_service("nginx")["volumes"]
    assert written
    assert not [path for path in written if path.startswith("/etc/nginx/conf.d/")]


def test_the_applied_pin_survives_a_recreated_nginx() -> None:
    """The deploy recreates nginx whenever its service changes; a pin kept in
    the container layer would fall back to the service name mid-roll."""
    volumes = _compose_service("nginx")["volumes"]

    assert "nginx-upstream:/etc/nginx/upstream" in volumes


SERVICE_NAME = "server app:8001 resolve;\n"


@pytest.mark.parametrize(
    ("recorded", "routed"),
    [
        pytest.param("", SERVICE_NAME, id="first start"),
        pytest.param("server shop-app-2:8001 resolve;\n", None, id="mid-roll"),
        pytest.param(
            "server shop-app-9:8001 resolve;\n", SERVICE_NAME, id="container gone"
        ),
        # Kept, the service name on the old APP_BACKEND_PORT is a 502 for good.
        pytest.param("server app:8000 resolve;\n", SERVICE_NAME, id="other port"),
        pytest.param(
            "server shop-app-2:8001 resolve;\nserver shop-app-1:80011 resolve;\n",
            SERVICE_NAME,
            id="other port on one of two",
        ),
    ],
)
def test_a_starting_nginx_routes_where_the_deploy_left_it(
    tmp_path: Path, recorded: str, routed: str | None
) -> None:
    """Back on the service name in the middle of a roll, nginx would reach a
    container still booting or one already retired."""
    entrypoint = (NGINX_DIR / "entrypoint.sh").read_text(encoding="utf-8")
    script = tmp_path / "entrypoint.sh"
    script.write_text(
        entrypoint.replace("/etc/nginx/upstream", str(tmp_path)).replace(
            "/docker-entrypoint.sh", "echo started"
        )
    )
    getent = tmp_path / "getent"
    getent.write_text(
        '#!/bin/sh\ncase "$2" in app|shop-app-1|shop-app-2) ;; *) exit 2 ;; esac\n'
    )
    getent.chmod(0o755)
    (tmp_path / "app_upstream.applied").write_text(recorded)

    result = subprocess.run(
        ["/bin/sh", str(script), "nginx"],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "APP_BACKEND_PORT": "8001"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.stdout == "started nginx\n", result.stderr
    assert (tmp_path / "app_upstream.inc").read_text() == (routed or recorded)
    assert (tmp_path / "app_upstream.applied").read_text() == (routed or recorded)


def test_no_make_target_restarts_nginx() -> None:
    """A restart drops every connection in flight; a reload lets them finish."""
    makefile = (PROJECT_ROOT / "Makefile").read_text(encoding="utf-8")

    assert "restart nginx" not in makefile


def test_postgres_reads_the_shipped_config_at_every_start() -> None:
    """The config used to be copied into PGDATA by an initdb script, so a
    changed setting never reached a database that already existed, while the
    deploy rebuilt the image as if it would."""
    dockerfile = (PROJECT_ROOT / "infra/postgres/Dockerfile").read_text(
        encoding="utf-8"
    )
    volumes = _compose_service("postgres")["volumes"]

    assert (
        'CMD ["postgres", "-c", "config_file=/etc/postgresql/postgresql.conf"]'
        in dockerfile
    )
    assert "docker-entrypoint-initdb.d" not in dockerfile
    assert not [volume for volume in volumes if "postgresql.conf" in volume]


def test_the_app_takes_its_worker_count_from_the_environment() -> None:
    """A -w on the command line wins over WEB_CONCURRENCY, so a profile could
    never size the app."""
    argv = shlex.split(_compose_service("app")["command"])

    assert "-w" not in argv
    assert "--workers" not in argv
    assert not [arg for arg in argv if arg.startswith("--workers=")]
    assert _compose_service("app")["environment"]["WEB_CONCURRENCY"].isdigit()


BACKUP_STANZA_CREATE = "pgbackrest --stanza=main stanza-create"
BACKUP_CHECK = "pgbackrest --stanza=main check"
WAIT_ARCHIVER = "wait-archiver"


def test_the_backup_steps_are_bounded() -> None:
    """The outer timeout kills only the compose CLI; pgBackRest keeps running in
    the container unless the inner timeout bounds it too."""
    lines = _script().splitlines()

    for step, outer, inner in (
        (BACKUP_STANZA_CREATE, 300, 280),
        (BACKUP_CHECK, 350, 330),
        (WAIT_ARCHIVER, 350, 330),
    ):
        (line,) = (line for line in lines if step in line and "exec" in line)
        command = line.strip().replace("if ! ", "")
        assert command.startswith(f"timeout {outer} ")
        assert f"postgres postgres timeout {inner} {step}" in command


def test_the_deploy_lets_the_archiver_wait_end_by_itself() -> None:
    """Killed first, it would not say which segment is stuck and what to do."""
    wait = (PROJECT_ROOT / "infra/backup/bin/wait-archiver").read_text(encoding="utf-8")
    [limit] = re.findall(r"ARCHIVER_WAIT_SECONDS:-(\d+)", wait)
    [inner] = re.findall(r"timeout (\d+) wait-archiver", _script())
    assert int(inner) > int(limit)


def test_the_deploy_check_outlasts_the_archive_timeout() -> None:
    """Killed first, a check on a slow bucket reads as WAL not reaching the repository."""
    config = configparser.ConfigParser(interpolation=None)
    config.read(PROJECT_ROOT / "infra/backup/pgbackrest.conf", encoding="utf-8")
    (line,) = (line for line in _script().splitlines() if BACKUP_CHECK in line)
    match = re.search(r"postgres postgres timeout (\d+) pgbackrest", line)
    assert match is not None
    assert int(match.group(1)) > config["global"].getint("archive-timeout")


def test_pgbackrest_runs_as_postgres() -> None:
    lines = [
        line
        for line in _script().splitlines()
        if "pgbackrest " in line and "exec" in line
    ]

    assert lines
    assert all("exec -T -u postgres postgres" in line for line in lines)


def test_the_post_reboot_wait_lists_the_backup_sidecar_when_backups_are_on() -> None:
    """Without the profile `config` and `ps` never name the sidecar, and a
    crash-looping one passes `make server-reboot`."""
    tasks = yaml.safe_load(
        (
            PROJECT_ROOT / "infra/ansible/roles/app_checkout/tasks/stack_health.yml"
        ).read_text(encoding="utf-8")
    )
    commands = {
        task["name"]: task["ansible.builtin.command"]["cmd"]
        for task in tasks
        if "ansible.builtin.command" in task
    }
    compose = next(
        task["ansible.builtin.set_fact"]["app_checkout_stack_compose"]
        for task in tasks
        if "app_checkout_stack_compose" in task.get("ansible.builtin.set_fact", {})
    )

    assert (
        commands["Read whether backups are on"]
        == "python3 scripts/ops/check_env.py --enabled BACKUP_ENABLED"
    )
    assert "--profile backup" in compose
    assert commands["Read the services that should be running"].startswith(
        "{{ app_checkout_stack_compose }} "
    )
    assert commands[
        "Wait for every long-running service to be up and healthy"
    ].startswith("{{ app_checkout_stack_compose }} ")
