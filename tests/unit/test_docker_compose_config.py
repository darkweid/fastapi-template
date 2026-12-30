from ipaddress import ip_address, ip_network
import json
from pathlib import Path
import re
import shlex
from typing import Any

import pytest
from taskiq_redis import RedisStreamBroker
import yaml

from scripts.ops.check_env import parse_env
from src.main.config import AppConfig
from taskiq_worker.broker import create_production_broker
from taskiq_worker.receiver import IdempotencyReceiver
from taskiq_worker.worker_heartbeat import MIN_UPTIME_SECONDS

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _compose() -> dict[str, Any]:
    text = (PROJECT_ROOT / "infra/docker-compose.yml").read_text(encoding="utf-8")
    loaded: dict[str, Any] = yaml.safe_load(text)
    return loaded


def _app_network_ipam() -> list[dict[str, str]]:
    configs: list[dict[str, str]] = _compose()["networks"]["app-network"]["ipam"][
        "config"
    ]
    return configs


def test_app_network_carries_both_address_families() -> None:
    """Without an IPv6 subnet Docker hands every IPv6 client to nginx from the IPv4
    gateway, and all of them share one rate limit."""
    network = _compose()["networks"]["app-network"]

    assert network["enable_ipv6"] is True
    assert [ip_network(ipam["subnet"]).version for ipam in _app_network_ipam()] == [
        4,
        6,
    ]
    assert ip_network(_app_network_ipam()[1]["subnet"]).subnet_of(
        ip_network("fd00::/8")  # type: ignore[arg-type]
    )


@pytest.mark.parametrize("family", [0, 1], ids=["ipv4", "ipv6"])
def test_app_network_hands_out_addresses_outside_its_gateway(family: int) -> None:
    """Docker forwards the connections it proxies to a published port from the
    gateway; the range containers draw from must not hold it, or trusting nginx's
    range would trust those clients too."""
    ipam = _app_network_ipam()[family]
    subnet = ip_network(ipam["subnet"])
    address_range = ip_network(ipam["ip_range"])
    gateway = ip_address(ipam["gateway"])

    assert address_range.subnet_of(subnet)  # type: ignore[arg-type]
    assert gateway in subnet
    assert gateway not in address_range


def test_trust_proxy_hosts_default_is_loopback_and_the_app_network_range() -> None:
    """A wider default (every private network) held the gateway, so any client
    Docker proxies could forge X-Forwarded-For and pick its own rate-limit bucket."""
    default = AppConfig.model_fields["TRUST_PROXY_HOSTS"].default

    ranges = [ipam["ip_range"] for ipam in _app_network_ipam()]
    assert default == ["127.0.0.1", "::1", *ranges]


def test_env_example_trusts_the_same_proxy_hosts_as_the_default() -> None:
    example = parse_env(PROJECT_ROOT / ".env.example")

    assert (
        json.loads(example["TRUST_PROXY_HOSTS"])
        == AppConfig.model_fields["TRUST_PROXY_HOSTS"].default
    )


def test_redis_gets_its_own_password_and_no_other_secret() -> None:
    """The app's env_file carries every secret of the stack - JWT keys, SMTP,
    S3 - and Redis needs one of them. A process holding the rest is one more
    place for them to leak from."""
    redis = _compose()["services"]["redis"]

    assert "env_file" not in redis
    assert redis["environment"] == {"REDISCLI_AUTH": "${REDIS_PASSWORD}"}
    assert " -a " not in " ".join(redis["healthcheck"]["test"])


def test_only_nginx_is_published_beyond_loopback() -> None:
    """A port published on every address bypasses ufw: a database the internet
    reaches."""
    for path in (
        PROJECT_ROOT / "infra/docker-compose.yml",
        *RESOURCES_DIR.glob("*/compose.yml"),
    ):
        services = yaml.safe_load(path.read_text(encoding="utf-8"))["services"]
        published = {
            name
            for name, service in services.items()
            for port in service.get("ports", [])
            if not str(port).startswith("127.0.0.1:")
        }
        assert published <= {"nginx"}, path
        assert not [n for n, s in services.items() if "network_mode" in s], path


def test_redis_keeps_what_it_accepted() -> None:
    """Sessions and queued tasks live here next to the cache: none may be evicted,
    and none may be gone with a restart."""
    settings = [
        line.split()
        for line in (PROJECT_ROOT / "infra/redis.conf").read_text().splitlines()
        if line and not line.startswith("#")
    ]

    assert ["maxmemory-policy", "noeviction"] in settings
    assert ["appendonly", "yes"] in settings
    assert "./redis.conf:/etc/redis/redis.conf:ro" in (
        _compose()["services"]["redis"]["volumes"]
    )
    # A flag on the command line wins over the file.
    command = shlex.split(_compose()["services"]["redis"]["command"])
    assert command[1:3] == ["/etc/redis/redis.conf", "--requirepass"]
    assert len(command) == 4


def test_the_worker_runs_the_receiver_that_drops_duplicates() -> None:
    """taskiq's own receiver runs a task again on every redelivery."""
    shell = shlex.split(_compose()["services"]["worker"]["command"])
    argv = shlex.split(shell[-1])
    receiver = argv[argv.index("--receiver") + 1]

    assert receiver == f"{IdempotencyReceiver.__module__}:IdempotencyReceiver"


def test_the_app_healthcheck_depends_on_nothing() -> None:
    """On /ready/ a database outage would fail every deploy meant to fix it."""
    test = _compose()["services"]["app"]["healthcheck"]["test"]

    assert test[-1].endswith("/live/")


RESOURCES_DIR = PROJECT_ROOT / "infra/resources"
POSTGRES_CONF = PROJECT_ROOT / "infra/postgres/postgresql.conf"
PROFILE_CONF_DIR = "/etc/postgresql/conf.d"
SIZED_SERVICES = {"postgres", "app", "worker", "scheduler", "nginx", "redis", "backup"}


def _profiles() -> list[Path]:
    return sorted(path for path in RESOURCES_DIR.iterdir() if path.is_dir())


def _profile_compose(profile: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(
        (profile / "compose.yml").read_text(encoding="utf-8")
    )
    return loaded


def _settings(path: Path) -> dict[str, str]:
    settings = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line and "=" in line:
            key, _, value = line.partition("=")
            settings[key.strip()] = value.strip()
    return settings


def test_the_shipped_profiles_are_complete() -> None:
    """deploy.sh refuses a profile missing either file, so a half-written one
    fails a deploy instead of a test."""
    assert {profile.name for profile in _profiles()} >= {"stage", "production"}
    for profile in _profiles():
        assert (profile / "compose.yml").is_file(), profile.name
        assert (profile / "postgres/sizing.conf").is_file(), profile.name


def test_a_profile_sizes_only_services_the_base_file_declares() -> None:
    """An overlay naming a service the base lacks creates a half-defined one;
    a misspelled name leaves the real service on the local default."""
    base_services = set(_compose()["services"])
    for profile in _profiles():
        services = _profile_compose(profile)["services"]

        assert set(services) <= base_services, profile.name
        assert set(services) == SIZED_SERVICES, profile.name
        for name, service in services.items():
            limits = service["deploy"]["resources"]["limits"]
            assert {"cpus", "memory"} <= set(limits), f"{profile.name}/{name}"
        assert services["app"]["environment"]["WEB_CONCURRENCY"].isdigit()
        assert "shm_size" in services["postgres"]


def test_a_profile_builds_its_own_sizing_into_postgres() -> None:
    """The sizing is baked into the image, so a changed file is a new image
    `up` recreates the server on; a bind mount would leave it running on the
    old values. An overlay naming another profile would size the box wrongly."""
    dockerfile = (PROJECT_ROOT / "infra/postgres/Dockerfile").read_text(
        encoding="utf-8"
    )
    for profile in _profiles():
        postgres = _profile_compose(profile)["services"]["postgres"]

        assert postgres["build"]["args"]["RESOURCE_PROFILE"] == profile.name
        assert "volumes" not in postgres, profile.name

    assert "ARG RESOURCE_PROFILE=" in dockerfile
    # Only the selected profile's postgres/ joins the build cache key: a wider
    # mount would recreate the server on an edit to any profile or compose.yml.
    assert (
        "source=infra/${RESOURCE_PROFILE:+resources/$RESOURCE_PROFILE/}postgres,"
        in dockerfile
    )
    assert "install -m 0644 /tmp/profile/*.conf /etc/postgresql/conf.d/" in dockerfile


def test_a_profile_keeps_the_base_redis_command() -> None:
    """The overlay replaces the command whole: dropping --requirepass would
    leave Redis open on the network."""
    base_command = _compose()["services"]["redis"]["command"]
    for profile in _profiles():
        command = _profile_compose(profile)["services"]["redis"]["command"]

        assert re.fullmatch(
            re.escape(base_command) + r" --maxmemory \d+[kmg]b", command
        ), profile.name


def _worker_argv() -> list[str]:
    shell, flag, script = shlex.split(_compose()["services"]["worker"]["command"])
    assert (shell, flag) == ("sh", "-c")
    return shlex.split(script)


def _worker_processes(profile: Path) -> int:
    environment = {
        **_compose()["services"]["worker"]["environment"],
        **_profile_compose(profile)["services"]["worker"].get("environment", {}),
    }
    return int(environment["WORKER_PROCESSES"])


def test_the_worker_and_its_healthcheck_read_one_process_count() -> None:
    """A count written in the command as well would leave the healthcheck waiting
    for processes that do not exist, or blind to some that do."""
    argv = _worker_argv()

    assert argv[0] == "exec"  # or the shell, not taskiq, gets the stop signal
    assert argv[argv.index("--workers") + 1] == "$$WORKER_PROCESSES"
    worker = _compose()["services"]["worker"]
    assert worker["healthcheck"]["test"][-1] == "taskiq_worker.worker_heartbeat"


def test_a_process_reads_no_more_messages_than_it_runs_at_once() -> None:
    """The rest of a larger read waits in this process, out of reach of an idle
    one, and for ten minutes if this one dies."""
    argv = _worker_argv()
    broker = create_production_broker()

    assert isinstance(broker, RedisStreamBroker)
    assert broker.count == int(argv[argv.index("--max-async-tasks") + 1])


def test_a_worker_has_time_for_its_first_heartbeat() -> None:
    """A deploy rolls back a worker that turns unhealthy, so a slow start must not
    reach the first counted failure."""
    healthcheck = _compose()["services"]["worker"]["healthcheck"]

    assert int(healthcheck["start_period"].removesuffix("s")) >= 3 * MIN_UPTIME_SECONDS
    assert int(healthcheck["start_interval"].removesuffix("s")) < MIN_UPTIME_SECONDS


def test_the_scheduler_is_stopped_by_the_signal_it_handles() -> None:
    scheduler = _compose()["services"]["scheduler"]

    assert scheduler["stop_signal"] == "SIGINT"
    # The default killed it, exit 137, after its shutdown on a loaded host.
    assert "stop_grace_period" in scheduler


def test_the_scheduler_leaves_logging_to_the_application() -> None:
    """The CLI configures root before it imports the application, whose own format,
    scrubbing and stderr for errors then never apply."""
    command = _compose()["services"]["scheduler"]["command"]

    assert "--no-configure-logging" in command.split()


def test_a_profile_has_connections_for_a_rolling_deploy() -> None:
    """During a roll two app containers hold their pools at once beside the
    worker and the scheduler; past max_connections the new container fails its
    first queries."""
    example = parse_env(PROJECT_ROOT / ".env.example")
    api_pool = int(example["DB_POOL_SIZE"]) + int(example["DB_MAX_OVERFLOW"])
    tasks_pool = int(example["DB_TASKS_POOL_SIZE"]) + int(
        example["DB_TASKS_MAX_OVERFLOW"]
    )
    for profile in _profiles():
        web_workers = int(
            _profile_compose(profile)["services"]["app"]["environment"][
                "WEB_CONCURRENCY"
            ]
        )
        sizing = _settings(profile / "postgres/sizing.conf")
        app_containers = 2 * web_workers * api_pool
        worker = _worker_processes(profile) * (tasks_pool + api_pool)
        scheduler = tasks_pool + api_pool
        migration, psql = 1, 1
        needed = app_containers + worker + scheduler + migration + psql

        assert int(sizing["max_connections"]) >= needed, profile.name


def test_postgres_reads_the_profile_last() -> None:
    """A later setting wins, so an include ahead of the base sizing would let
    the base values override the profile."""
    directives = [
        line.strip()
        for line in POSTGRES_CONF.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    dockerfile = (PROJECT_ROOT / "infra/postgres/Dockerfile").read_text(
        encoding="utf-8"
    )

    assert directives[-1] == f"include_dir '{PROFILE_CONF_DIR}'"
    # The server refuses to start on an include_dir that does not exist.
    assert f"mkdir -p {PROFILE_CONF_DIR}" in dockerfile


def test_the_pgbackrest_config_directory_is_enterable() -> None:
    """COPY --chmod=0644 gives the directory it creates the same mode, and then
    neither postgres nor supercronic can read the config or the crontab."""
    dockerfile = (PROJECT_ROOT / "infra/postgres/Dockerfile").read_text(
        encoding="utf-8"
    )

    assert "chmod 0755 /etc/pgbackrest" in dockerfile


def test_the_app_image_is_compiled_after_its_code_is_copied() -> None:
    """The runtime writes no bytecode, so whatever the build leaves uncompiled is
    compiled again on every start, inside the service's CPU limit: on 0.5 CPU that
    made each restart of a service about 2.5 seconds longer."""
    dockerfile = (PROJECT_ROOT / "infra/docker/Dockerfile").read_text(encoding="utf-8")
    compile_line = next(
        line for line in dockerfile.splitlines() if "compileall" in line
    )

    # pip compiles the dependencies itself, unless told not to.
    assert "--no-compile" not in dockerfile
    assert "/app" in compile_line.split()
    assert "/usr/local/lib/python3.14" in compile_line.split()
    assert (
        dockerfile.index("COPY --chown=appuser:appuser . .")
        < dockerfile.index(compile_line)
        < dockerfile.index("USER appuser")
    )


BACKUP_ENV_FILE = "../.env.backup"


def _env_file_paths(service: dict[str, Any]) -> list[str]:
    entries = service.get("env_file", [])
    if isinstance(entries, str):
        entries = [entries]
    return [entry if isinstance(entry, str) else entry["path"] for entry in entries]


def test_only_postgres_and_backup_load_the_backup_env() -> None:
    """The repository keys and the cipher passphrase must not reach the app,
    worker or scheduler, which run user-facing code."""
    loaders = {
        name
        for name, service in _compose()["services"].items()
        if BACKUP_ENV_FILE in _env_file_paths(service)
    }

    assert loaders == {"postgres", "backup"}


def test_the_backup_env_is_optional() -> None:
    """A box with backups off has no .env.backup; a required file would stop
    compose from starting the stack at all."""
    for name in ("postgres", "backup"):
        entries = _compose()["services"][name]["env_file"]
        entry = next(e for e in entries if e["path"] == BACKUP_ENV_FILE)

        assert entry["required"] is False, name


def test_the_backup_sidecar_runs_only_in_its_profile() -> None:
    """Without the profile a plain `up` would start a container that cannot
    reach a repository."""
    assert _compose()["services"]["backup"]["profiles"] == ["backup"]


def test_the_sidecar_sees_the_same_data_and_socket_as_postgres() -> None:
    """pgBackRest reads the data directory and talks to the server over the
    unix socket, so both volumes are shared."""
    services = _compose()["services"]
    shared = {
        "postgres-data:/var/lib/postgresql",
        "postgres-socket:/var/run/postgresql",
    }

    assert shared <= set(services["postgres"]["volumes"])
    assert set(services["backup"]["volumes"]) == shared
    assert services["backup"]["user"] == "postgres"
    assert (
        services["backup"]["depends_on"]["postgres"]["condition"] == "service_healthy"
    )


def test_the_sidecar_runs_the_postgres_image() -> None:
    """The backup tool must match the server's version and extensions, so the
    sidecar is the same image and never builds its own."""
    services = _compose()["services"]

    assert services["backup"]["image"] == services["postgres"]["image"]
    assert "build" not in services["backup"]


def test_pgbackrest_logs_in_as_the_database_owner() -> None:
    """With POSTGRES_USER set the image creates no `postgres` role, so
    pgBackRest's default login would be refused."""
    for name in ("postgres", "backup"):
        environment = _compose()["services"][name]["environment"]

        assert environment["PGBACKREST_PG1_USER"] == "${POSTGRES_USER}", name


def test_the_sidecar_has_no_healthcheck() -> None:
    """supercronic exposes none; the heartbeats are the health signal."""
    assert "healthcheck" not in _compose()["services"]["backup"]


def test_the_postgres_healthcheck_goes_over_tcp() -> None:
    """The official image runs an init server on the unix socket only while it
    initialises a fresh volume. A socket check answers healthy during it, so
    `up --wait` could return mid-init and stanza-create run across the restart."""
    for name in ("docker-compose.yml", "docker-compose.test.yml"):
        compose = yaml.safe_load((PROJECT_ROOT / "infra" / name).read_text("utf-8"))
        test = compose["services"]["postgres"]["healthcheck"]["test"]
        assert "pg_isready -h 127.0.0.1 " in " ".join(test), name


def test_postgres_runs_under_an_init_wherever_it_is_started() -> None:
    """The postmaster as PID 1 reads the nonzero exit of an orphan, pgBackRest's async
    archiver or a healthcheck that timed out, as a crashed backend of its own."""
    for name in (
        "docker-compose.yml",
        "docker-compose.test.yml",
        "backup/smoke/docker-compose.yml",
    ):
        text = (PROJECT_ROOT / "infra" / name).read_text(encoding="utf-8")
        assert yaml.safe_load(text)["services"]["postgres"]["init"] is True, name
    assert "--init" in (PROJECT_ROOT / "scripts/ops/backup_verify.sh").read_text()


def test_the_containers_a_deploy_replaces_log_to_the_journal() -> None:
    """A log driver's files go with the container: the logs of an app container a
    deploy replaced, the one that failed included, were gone with it."""
    services = _compose()["services"]
    on_journal = {
        name
        for name, service in services.items()
        if service.get("logging", {}).get("driver") == "journald"
    }
    assert on_journal == {"app", "worker", "scheduler"}
    for name in on_journal:
        # rsyslog drops lines by this prefix (infra/ansible, base role).
        assert services[name]["logging"]["options"]["tag"] == "docker/{{.Name}}"
        # journalctl COM_DOCKER_COMPOSE_SERVICE=app finds a scaled app's containers.
        assert (
            services[name]["logging"]["options"]["labels"]
            == "com.docker.compose.service"
        )


class _OverrideLoader(yaml.SafeLoader):
    """Reads compose's `!reset` and `!override` tags."""


_OverrideLoader.add_constructor("!reset", lambda loader, node: None)
_OverrideLoader.add_constructor(
    "!override", lambda loader, node: loader.construct_sequence(node)
)


def _override_services() -> dict[str, Any]:
    text = (PROJECT_ROOT / "infra/docker-compose.override.yml").read_text(
        encoding="utf-8"
    )
    services: dict[str, Any] = yaml.load(text, Loader=_OverrideLoader)[  # nosec B506
        "services"
    ]
    return services


def test_the_dev_overlay_publishes_the_app_on_loopback_alone() -> None:
    """Docker's own rules pass a published port around a laptop's firewall."""
    services = _override_services()

    assert {name for name, service in services.items() if "ports" in service} == {
        "app",
        "nginx",
    }
    assert all(port.startswith("127.0.0.1:") for port in services["app"]["ports"])


def test_the_reloading_dev_worker_is_checked_for_one_process() -> None:
    worker = _override_services()["worker"]

    assert "--receiver taskiq_worker.receiver:IdempotencyReceiver" in worker["command"]
    assert "--reload" in worker["command"]
    assert worker["environment"]["WORKER_PROCESSES"] == "1"


def test_the_dev_override_drops_the_journald_driver() -> None:
    """Docker Desktop has no journald: a container with that driver does not start."""
    override = _override_services()
    for name, service in _compose()["services"].items():
        if "logging" in service:
            assert "logging" in override[name]
            assert override[name]["logging"] is None


def test_dev_containers_that_mount_the_sources_run_as_their_owner() -> None:
    """On Linux the image's own user cannot read the 0600 .env or write a migration."""
    services = _override_services()
    mounted = {
        name
        for name, service in services.items()
        if "..:/app" in service.get("volumes", [])
    }

    assert mounted == {"app", "worker", "scheduler"}
    assert {services[name].get("user") for name in mounted} == {"${DEV_USER:-appuser}"}
    makefile = (PROJECT_ROOT / "Makefile").read_text(encoding="utf-8")
    assert "\n\tDEV_USER=$(DEV_USER) $(DOCKER_COMPOSE_DEV) up " in makefile
