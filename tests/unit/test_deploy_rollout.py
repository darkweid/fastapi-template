"""
Runs the real infra/deploy/deploy.sh against tests/helpers/fake_docker.py, which keeps
the containers, tags and routing and reports a request nobody could have answered.
"""

import fcntl
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess

import pytest
import yaml

from tests.helpers.deploy_box import PROJECT_ROOT, REGISTRY, DeployBox

DEPLOY_SCRIPT = (PROJECT_ROOT / "infra/deploy/deploy.sh").read_text(encoding="utf-8")
LAST_GOOD = re.findall(r"^LOCAL_IMAGE=(.+)$", DEPLOY_SCRIPT, re.M)[0] + ":last-good"
WORKER_STEP = "--wait worker scheduler"
IS_ONE_OFF = "com.docker.compose.oneoff"
HEALTH = "inspect -f {{.State.Status}} {{if"


@pytest.fixture
def box(tmp_path: Path) -> DeployBox:
    return DeployBox(tmp_path)


@pytest.fixture(scope="module")
def deployed_once(tmp_path_factory: pytest.TempPathFactory) -> DeployBox:
    box = DeployBox(tmp_path_factory.mktemp("deployed"))
    result = box.deploy("v1")
    assert result.returncode == 0, result.stdout
    return box


@pytest.fixture
def running(box: DeployBox, deployed_once: DeployBox) -> DeployBox:
    """A box v1 was deployed to, about to get code with a new migration."""
    box.continue_from(deployed_once)
    box.set(head="rev2")
    return box


def _all_on(version: str) -> dict[str, list[str]]:
    return {"app": [version], "worker": [version], "scheduler": [version]}


@pytest.mark.parametrize("build", [False, True])
def test_a_deploy_moves_the_whole_stack_and_refuses_no_request(
    running: DeployBox, build: bool
) -> None:
    result = running.deploy("v2", build=build)

    assert result.returncode == 0, result.stdout
    assert running.versions() == _all_on("v2")
    assert running.state["revision"] == "rev2"
    assert running.state["routing"] == ["app"]
    assert running.state["violations"] == []


def test_a_new_container_may_take_a_while_to_start(running: DeployBox) -> None:
    running.health("v2", "app", *["starting"] * 5, "healthy")

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    assert running.versions() == _all_on("v2")
    assert running.state["violations"] == []


def test_an_app_that_never_turns_healthy_serves_nothing(running: DeployBox) -> None:
    running.health("v2", "app", "starting", "unhealthy")
    before = running.ids("app") + running.ids("worker") + running.ids("scheduler")

    result = running.deploy("v2")

    assert result.returncode == 1
    after = running.ids("app") + running.ids("worker") + running.ids("scheduler")
    assert after == before
    assert running.state["violations"] == []


@pytest.mark.parametrize("build", [False, True])
def test_a_broken_worker_takes_the_whole_stack_back(
    running: DeployBox, build: bool
) -> None:
    """A build on the box moves the tag, and Docker 29 drops an image with no tag
    left: the previous version has to hold a tag of its own."""
    running.deploy("v2", build=build)
    running.health("v3", "worker", "unhealthy")

    result = running.deploy("v3", build=build)

    assert result.returncode == 1
    assert running.versions() == _all_on("v2")
    assert running.state["violations"] == []


def test_a_rebuild_that_changes_nothing_is_the_same_version(
    running: DeployBox,
) -> None:
    """compose keeps the worker and the scheduler then. Under a new image id they
    looked outdated, and the next failed roll recreated a good stack."""
    running.deploy("v2", build=True)
    kept = running.ids("worker") + running.ids("scheduler")

    result = running.deploy("v2", build=True)

    assert running.ids("worker") + running.ids("scheduler") == kept
    assert "do not run the same image" not in result.stdout
    running.health("v3", "app", "unhealthy")
    assert running.deploy("v3", build=True).returncode == 1
    assert running.ids("worker") + running.ids("scheduler") == kept


def test_the_first_build_over_an_untagged_version_can_go_back(
    running: DeployBox,
) -> None:
    """No deploy has recorded a good version here: the running one is the next best."""
    running.deploy("v2", build=True)
    tags = {k: v for k, v in running.state["tags"].items() if k != LAST_GOOD}
    running.set(tags=tags)
    running.health("v3", "worker", "unhealthy")

    result = running.deploy("v3", build=True)

    assert result.returncode == 1
    assert running.versions() == _all_on("v2")


def test_a_rerun_after_an_interrupted_deploy_goes_back_to_the_good_version(
    running: DeployBox,
) -> None:
    """The interrupted deploy left its app serving. Taking that for the previous
    version rolled the stack back to the broken one."""
    running.health("v2", "worker", "unhealthy")
    running.plan("kill", WORKER_STEP)
    running.deploy("v2")
    assert running.versions()["app"] == ["v2"]

    result = running.deploy("v2")

    assert result.returncode == 1
    assert running.versions() == _all_on("v1")
    assert running.state["violations"] == []
    # The interrupted deploy applied them, so this one saw no change to report.
    assert "the migrations stay applied" in result.stdout


def test_a_failed_app_after_an_interrupted_deploy_goes_back_too(
    running: DeployBox,
) -> None:
    """Keeping the serving app would leave v2 beside the worker of v1."""
    running.plan("kill", WORKER_STEP)
    running.deploy("v2")
    running.health("v3", "app", "unhealthy")

    result = running.deploy("v3")

    assert result.returncode == 1
    assert running.versions() == _all_on("v1")
    assert running.state["violations"] == []


def test_a_worker_left_on_another_version_goes_back_with_a_failed_app(
    running: DeployBox,
) -> None:
    """The rollback of v2 brought the app back and failed on the worker."""
    running.health("v2", "worker", "unhealthy")
    running.plan("fail", WORKER_STEP, nth=2)
    running.deploy("v2")
    assert running.versions()["app"] == ["v1"]
    assert running.versions()["worker"] == ["v2"]
    running.health("v3", "app", "unhealthy")

    running.deploy("v3")

    assert running.versions() == _all_on("v1")


def test_the_app_goes_back_when_the_worker_cannot(running: DeployBox) -> None:
    """A fault of the box fails the worker of every version. The script used to
    exit there, with the app left on the new one."""
    for version in ("v1", "v2"):
        running.health(version, "worker", "unhealthy")

    result = running.deploy("v2")

    assert result.returncode == 1
    assert running.versions() == _all_on("v1")
    assert "THE ROLLBACK IS INCOMPLETE" in result.stdout


def test_a_first_deploy_with_a_broken_worker_fails(box: DeployBox) -> None:
    box.health("v1", "worker", "unhealthy")

    result = box.deploy("v1")

    assert result.returncode == 1
    assert "no previous image" in result.stdout


def test_a_failed_deploy_is_never_the_good_version(running: DeployBox) -> None:
    running.health("v2", "worker", "unhealthy")
    running.deploy("v2")

    assert running.state["tags"][LAST_GOOD] == "v1"


def test_a_failed_migration_rolls_nothing(running: DeployBox) -> None:
    running.set(migration_ok=False)
    before = [c["id"] for c in running.state["containers"]]

    result = running.deploy("v2")

    assert result.returncode == 1
    assert [c["id"] for c in running.state["containers"]] == before
    assert running.versions() == _all_on("v1")


def test_a_broken_nginx_configuration_changes_nothing(running: DeployBox) -> None:
    running.set(nginx_config_ok=False)
    before = running.state["containers"]

    result = running.deploy("v2")

    assert result.returncode == 1
    assert running.state["containers"] == before
    assert running.state["revision"] == "rev1"


@pytest.mark.parametrize(
    ("step", "nth"),
    [
        ("nginx -s reload", 1),
        ("nginx -s reload", 2),
        ("nginx -s reload", 3),
        ("app_upstream.inc.next", 2),
        # After the reload: nginx is on the new container by then.
        ("app_upstream.applied.next", 2),
        ("ps -a -q app", 1),
        # Read as no healthy container, it would leave nginx on the service name,
        # which reaches the new one before it is healthy.
        ("ps -a -q app", 2),
        # After the scale-up.
        ("ps -a -q app", 3),
        (IS_ONE_OFF, 1),
        (IS_ONE_OFF, 2),
        (IS_ONE_OFF, 3),
        (IS_ONE_OFF, 4),
        (HEALTH, 1),
        ("inspect -f {{.Name}}", 1),
        ("inspect -f {{.Name}}", 2),
        ("--scale app=2", 1),
        ("stop c", 1),
    ],
)
def test_a_failed_step_of_the_roll_refuses_no_request(
    running: DeployBox, step: str, nth: int
) -> None:
    """roll_app runs as a condition, where errexit is off: a step whose status
    nobody reads would go on to stop the serving container."""
    running.health("v2", "app", "starting", "starting", "starting", "healthy")
    running.plan("fail", step, nth=nth)

    result = running.deploy("v2")

    assert result.returncode == 1
    assert running.state["violations"] == []


def test_a_new_container_that_cannot_be_removed_gets_no_request(
    running: DeployBox,
) -> None:
    """The service name would reach it too."""
    running.health("v2", "app", "starting", "unhealthy")
    running.plan("fail", "stop c")
    running.plan("fail", "rm -f c")

    result = running.deploy("v2")

    assert result.returncode == 1
    assert "nginx stays on the previous one" in result.stdout
    assert running.versions() == _all_on("v1")
    assert running.state["violations"] == []


@pytest.mark.parametrize(("step", "nth"), [("/proc/", 1), ("ps -q nginx", 4)])
def test_a_failed_look_at_the_old_nginx_workers_is_repeated(
    running: DeployBox, step: str, nth: int
) -> None:
    """Read as no worker left, it stopped the old app under the requests they carry."""
    running.plan("fail", step, nth=nth)

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    assert running.state["violations"] == []


def test_the_app_does_not_roll_while_nginx_is_down(running: DeployBox) -> None:
    containers = [c for c in running.state["containers"] if c["service"] != "nginx"]
    running.set(containers=containers, starts={"nginx": "exited"})
    app = running.ids("app")

    result = running.deploy("v2")

    assert result.returncode == 1
    assert "nginx is not running" in result.stdout
    assert running.ids("app") == app


def test_a_retired_version_does_not_come_back_after_an_interruption(
    running: DeployBox,
) -> None:
    """Killed after the cutover, the deploy leaves both containers healthy and nginx
    on the new one. The next deploy keeps that one serving, not the old."""
    [old] = running.ids("app")
    running.plan("kill", "/proc/")
    running.deploy("v2")
    assert len(running.ids("app")) == 2

    result = running.deploy("v3")

    assert result.returncode == 0, result.stdout
    calls = running.state["calls"]
    assert running.position(f"stop {old}") < running.position("--scale app=2")
    assert not [call for call in calls if "--scale app=3" in call]
    assert running.versions() == _all_on("v3")
    assert running.state["violations"] == []


def test_a_name_that_cannot_be_read_does_not_bring_the_retired_version_back(
    running: DeployBox,
) -> None:
    """Read as not pinned, every healthy container would count as serving."""
    running.plan("kill", "/proc/")
    running.deploy("v2")
    assert len(running.ids("app")) == 2
    # The second name read is the one of the container nginx is pinned to.
    running.plan("fail", "inspect -f {{.Name}}", nth=2)

    result = running.deploy("v3")

    assert result.returncode == 1
    assert running.state["violations"] == []


def test_a_one_off_container_is_left_alone(running: DeployBox) -> None:
    """`compose run app ...` belongs to the service, so compose lists it: a script
    someone runs by hand was stopped as a leftover of an interrupted deploy."""
    [app] = [c for c in running.state["containers"] if c["service"] == "app"]
    one_off = {**app, "id": "manual", "name": "shop-app-run-1", "one_off": True}
    running.set(containers=[*running.state["containers"], one_off])

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    assert "manual" in running.ids("app")
    assert running.versions() == _all_on("v2")


def test_redis_restarts_only_on_a_changed_configuration(running: DeployBox) -> None:
    """compose does not look into a mounted file, so a change never arrived."""
    [redis] = running.ids("redis")
    assert running.deploy("v2").returncode == 0
    assert running.ids("redis") == [redis]
    assert not [call for call in running.state["calls"] if "run -d" in call]
    with (running.root / "infra/redis.conf").open("a") as conf:
        conf.write("maxclients 500\n")

    result = running.deploy("v3")

    assert result.returncode == 0, result.stdout
    [recreated] = running.ids("redis")
    assert recreated != redis


@pytest.mark.parametrize("service_changed", [False, True])
def test_a_redis_configuration_that_does_not_start_leaves_redis_alone(
    running: DeployBox, service_changed: bool
) -> None:
    """Every session, rate limit and queued task goes through the running one."""
    [redis] = running.ids("redis")
    running.set(outdated=["redis"] if service_changed else [])
    with (running.root / "infra/redis.conf").open("a") as conf:
        conf.write("no-such-directive yes\n")

    result = running.deploy("v2")

    assert result.returncode == 1
    assert running.ids("redis") == [redis]
    assert running.versions() == _all_on("v1")
    assert "FATAL CONFIG FILE ERROR" in result.stdout
    assert "the-password" not in result.stdout
    assert re.search(r"redis-1: redis \(redis\), running healthy", result.stdout)


def test_an_interrupted_trial_of_redis_does_not_block_the_next_one(
    running: DeployBox,
) -> None:
    with (running.root / "infra/redis.conf").open("a") as conf:
        conf.write("maxclients 500\n")
    running.plan("kill", "run -d")
    running.deploy("v2")
    assert len(running.ids("redis")) == 2

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    assert len(running.ids("redis")) == 1


def test_a_deploy_stopped_during_the_trial_of_redis_removes_it(
    running: DeployBox,
) -> None:
    with (running.root / "infra/redis.conf").open("a") as conf:
        conf.write("maxclients 500\n")
    running.plan("kill", "run -d", signal=signal.SIGTERM)

    running.deploy("v2")

    assert len(running.ids("redis")) == 1


def test_a_leftover_trial_of_redis_goes_with_an_unchanged_configuration(
    running: DeployBox,
) -> None:
    """The next deploy tries nothing then, so nothing else would remove it."""
    conf = running.root / "infra/redis.conf"
    shipped = conf.read_text()
    conf.write_text(f"{shipped}maxclients 500\n")
    running.plan("kill", "run -d")
    running.deploy("v2")
    assert len(running.ids("redis")) == 2
    conf.write_text(shipped)

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    assert len(running.ids("redis")) == 1


def test_a_leftover_trial_of_redis_that_stays_does_not_fail_the_deploy(
    running: DeployBox,
) -> None:
    running.plan("fail", "redis-trial")

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    assert "could not remove the container" in result.stdout


@pytest.mark.parametrize(
    ("profile", "refusal"),
    [
        ("", "RESOURCE_PROFILE is empty"),
        ("../stage", "is not a profile name"),
        ("Stage", "is not a profile name"),
        ("missing", "infra/resources/missing/compose.yml does not exist"),
        ("partial", "partial/postgres/sizing.conf does not exist"),
    ],
)
def test_a_deploy_refuses_a_profile_that_sizes_nothing(
    running: DeployBox, profile: str, refusal: str
) -> None:
    """A path in the name would load an overlay from anywhere on the box."""
    (running.root / "infra/resources/partial").mkdir()
    (running.root / "infra/resources/partial/compose.yml").touch()
    running.set_env("RESOURCE_PROFILE", profile)

    result = running.deploy("v2")

    assert result.returncode == 1
    assert refusal in result.stdout
    assert running.state["calls"] == []


def test_every_compose_call_sizes_the_box_by_its_profile(running: DeployBox) -> None:
    running.set_env("RESOURCE_PROFILE", '"stage"  # 4 CPU / 8 GB')
    running.deploy("v2")

    overlay = "-f infra/docker-compose.yml -f infra/resources/stage/compose.yml "
    calls = [c for c in running.state["calls"] if c.startswith("compose")]
    assert calls
    assert [c for c in calls if overlay not in c] == []
    assert running.position("build --pull postgres") < running.position(
        "up -d --wait postgres redis"
    )


def test_a_success_prunes_old_versions_of_this_application_only(
    running: DeployBox,
) -> None:
    """The box may serve other projects, whose images are theirs to keep."""
    old = f"{REGISTRY}:sha-v0"
    foreign = "ghcr.io/acme/other:sha-v0"
    tags = {**running.state["tags"], old: "v0", foreign: "other"}
    running.set(tags=tags, old=[old, foreign, f"{REGISTRY}:sha-v2", LAST_GOOD])

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    left = running.state["tags"]
    assert old not in left
    recent = f"{REGISTRY}:sha-v1"
    assert {foreign, recent, f"{REGISTRY}:sha-v2", LAST_GOOD} <= left.keys()
    assert running.state["violations"] == []


def test_the_good_version_survives_the_prune_of_a_box_that_builds(
    running: DeployBox,
) -> None:
    """There it shares a repository with the builds, and a build that comes from the
    cache keeps the date of the first one."""
    running.set(old=[LAST_GOOD])

    result = running.deploy("v2", build=True)

    assert result.returncode == 0, result.stdout
    assert running.state["tags"][LAST_GOOD] == "v2"


def test_a_failed_prune_does_not_fail_a_deploy_that_worked(running: DeployBox) -> None:
    running.plan("fail", "image prune")

    assert running.deploy("v2").returncode == 0


def test_a_failed_deploy_says_what_runs_and_where_the_database_is(
    running: DeployBox,
) -> None:
    """The old code now runs on the new schema: never without a word."""
    running.health("v2", "worker", "unhealthy")

    output = running.deploy("v2").stdout

    state = output[output.index("[deploy] state:") :]
    for service in ("app", "worker", "scheduler"):
        assert re.search(rf"{service}-1: {LAST_GOOD} \(v1\), running healthy", state)
    assert "database: revision rev2, was rev1 before this deploy" in state
    assert "migrations are not rolled back" in state


def test_a_stack_left_on_two_versions_is_named(running: DeployBox) -> None:
    running.health("v2", "worker", "unhealthy")
    # The roll of the rollback fails as well.
    running.plan("fail", "--scale app=2", nth=2)

    result = running.deploy("v2")

    assert result.returncode == 1
    assert "do not run the same image" in result.stdout
    assert "THE ROLLBACK IS INCOMPLETE" in result.stdout


def test_backups_are_checked_before_the_migrations(box: DeployBox) -> None:
    """The archive wrapper ships WAL only once the marker exists, and check needs
    it shipped; pgBackRest logs nowhere without its directory."""
    box.switch_backups_on()

    result = box.deploy("v1")

    assert result.returncode == 0, result.stdout
    assert box.state["backup"] == [
        "directories",
        "stanza",
        "marker",
        "check",
        "archiver",
        "sidecar",
        "migrations",
    ]
    box.set_env("BACKUP_ENABLED", "false")
    assert box.deploy("v2").returncode == 0
    assert box.ids("backup") == []


STANZA_CREATE = "pgbackrest --stanza=main stanza-create"
CHECK = "pgbackrest --stanza=main check"
OF_ANOTHER_CLUSTER = 28
LOCK_HELD = 50


@pytest.mark.parametrize("step", [STANZA_CREATE, CHECK, "wait-archiver"])
def test_a_failed_backup_step_migrates_nothing(running: DeployBox, step: str) -> None:
    running.switch_backups_on()
    running.plan("fail", step)

    result = running.deploy("v2")

    assert result.returncode == 1
    assert running.state["revision"] == "rev1"
    assert running.versions() == _all_on("v1")
    assert "restore" not in result.stdout


def _hold_the_lock(box: DeployBox) -> None:
    """Through every attempt of the deploy."""
    for _ in range(3):
        box.plan("fail", STANZA_CREATE, status=LOCK_HELD)


def test_a_running_backup_does_not_fail_the_deploy(running: DeployBox) -> None:
    """stanza-create needs the lock a backup or an expire holds for hours."""
    running.switch_backups_on()
    _hold_the_lock(running)

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    assert running.versions() == _all_on("v2")
    assert "restore" not in result.stdout


def test_a_segment_being_archived_does_not_cost_a_new_stanza(
    running: DeployBox,
) -> None:
    """archive-push holds the second lock stanza-create needs, for a moment. Skipped on
    a new repository path, the stanza would be missing and check fail."""
    running.switch_backups_on()
    running.plan("fail", STANZA_CREATE, status=LOCK_HELD)

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    assert "stanza" in running.state["backup"]


def test_a_missing_stanza_behind_a_held_lock_is_named(running: DeployBox) -> None:
    """An expire on the old repository path outlives the switch to a new one."""
    running.switch_backups_on()
    _hold_the_lock(running)
    running.plan("fail", CHECK, status=55)

    result = running.deploy("v2")

    assert result.returncode == 1
    assert "stanza-create could not run" in result.stdout
    assert running.state["revision"] == "rev1"


@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize(
    ("revision", "hint"),
    [("", "restore first"), ("rev1", "do not restore over data you need")],
)
def test_a_stanza_of_another_cluster_sends_only_an_empty_database_to_a_restore(
    running: DeployBox, busy: bool, revision: str, hint: str
) -> None:
    running.switch_backups_on()
    running.set(revision=revision)
    if busy:
        _hold_the_lock(running)
    running.plan("fail", CHECK if busy else STANZA_CREATE, status=OF_ANOTHER_CLUSTER)

    result = running.deploy("v2")

    assert result.returncode == 1
    assert hint in result.stdout
    assert running.state["revision"] == revision


def test_a_deploy_without_backups_says_so_at_its_end(running: DeployBox) -> None:
    output = running.deploy("v2").stdout

    assert "BACKUPS ARE OFF" in output[output.index("[deploy] state:") :]


def test_a_new_postgres_major_does_not_start_empty(running: DeployBox) -> None:
    """initdb would run in the new directory, and the app would serve an empty
    database beside the real one."""
    compose = running.root / "infra/docker-compose.yml"
    current = re.findall(r"PGDATA: (/var/lib/postgresql/\d+)/main", compose.read_text())
    compose.write_text(compose.read_text().replace(current[0], current[0] + "9"))

    result = running.deploy("v2")

    assert result.returncode == 1
    assert "docs/readme/backups.md" in result.stdout
    assert current[0] in result.stdout
    assert running.versions() == _all_on("v1")
    assert running.state["revision"] == "rev1"
    assert running.state["violations"] == []

    # The upgrade has made the new cluster; the old one stays beside it.
    running.make_cluster()
    assert running.deploy("v2").returncode == 0


# The lock


def _cd_script() -> str:
    """The step of _deploy.yml that runs over SSH, as GitHub hands it to the runner."""
    workflow = yaml.safe_load(
        (PROJECT_ROOT / ".github/workflows/_deploy.yml").read_text(encoding="utf-8")
    )
    [script] = [
        step["run"]
        for step in workflow["jobs"]["deploy"]["steps"]
        if step.get("name") == "Deploy over SSH"
    ]
    return re.sub(r"\$\{\{.*?\}\}", "x", script)


@pytest.fixture
def cd(running: DeployBox) -> tuple[list[str], dict[str, str]]:
    """CD deploying v2, with `ssh` running the script here."""
    running.set(registry={f"{REGISTRY}:sha-v2": "v2"})
    running.stub("ssh", "exec bash -s")
    running.stub("git", f'echo "$@" >> "{running.root}/../git.calls"')
    env = {
        "HOME": str(running.root.parent),
        "APP_DIR": str(running.root),
        "IMAGE": REGISTRY,
        "TAG": "sha-v2",
        "GITHUB_ACTOR": "someone",
        "ENVIRONMENT": "production",
    }
    return ["bash", "-e", "-c", _cd_script()], env


MANUAL_DEPLOY = ["bash", "infra/deploy/deploy.sh"]
REFUSAL = "another deploy or a restore is running"


def test_cd_does_not_wait_for_its_own_lock(
    running: DeployBox, cd: tuple[list[str], dict[str, str]]
) -> None:
    argv, env = cd

    result = running.run(argv, **env)

    assert result.returncode == 0, result.stdout
    assert running.versions() == _all_on("v2")


def test_a_manual_deploy_is_refused_while_cd_runs(
    running: DeployBox, cd: tuple[list[str], dict[str, str]]
) -> None:
    argv, env = cd
    running.plan("start", "alembic upgrade head", argv=MANUAL_DEPLOY)

    result = running.run(argv, **env)

    assert result.returncode == 0, result.stdout
    [[status, output]] = running.state["started"]
    assert status == 1
    assert REFUSAL in output


def test_a_second_manual_deploy_is_refused(running: DeployBox) -> None:
    running.plan("start", "alembic upgrade head", argv=MANUAL_DEPLOY)

    result = running.deploy("v2")

    assert result.returncode == 0, result.stdout
    [[status, output]] = running.state["started"]
    assert status == 1
    assert REFUSAL in output


def test_a_restore_and_a_deploy_exclude_each_other(running: DeployBox) -> None:
    """A deploy started meanwhile would start PostgreSQL on a half-restored directory."""
    ops = running.root / "scripts/ops"
    for name in ("backup_restore.sh", "backup_restore_wait.sh", "backup_info.py"):
        shutil.copy(PROJECT_ROOT / "scripts/ops" / name, ops / name)
    restore = ["bash", "scripts/ops/backup_restore.sh", "docker", "compose"]
    lock = os.open(running.root, os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX)

    result = running.run(restore, CONFIRM="1")
    os.close(lock)

    assert result.returncode == 1
    assert "a deploy or another restore is running" in result.stdout
    assert "nothing was stopped or changed" in result.stdout
    assert running.state["calls"] == []


def test_a_deploy_does_not_trust_a_lock_nobody_holds(running: DeployBox) -> None:
    """DEPLOY_LOCK_FD left in someone's shell must not switch the lock off."""
    # 0 is open and can be locked, 9 is closed.
    for descriptor in ("0", "9", "none"):
        result = running.run(MANUAL_DEPLOY, DEPLOY_LOCK_FD=descriptor)

        assert result.returncode == 1
        assert f"DEPLOY_LOCK_FD={descriptor} is not the lock" in result.stdout
        assert REFUSAL not in result.stdout
        assert running.state["calls"] == []


def test_cd_waits_for_a_manual_deploy_before_it_moves_the_checkout(
    running: DeployBox, cd: tuple[list[str], dict[str, str]]
) -> None:
    """Moved under a running deploy, the checkout would give it files of another
    version."""
    argv, env = cd
    git_calls = running.root.parent / "git.calls"
    lock = os.open(running.root, os.O_RDONLY)
    fcntl.flock(lock, fcntl.LOCK_EX)
    process = subprocess.Popen(
        argv,
        cwd=running.root.parent,
        env=running.env(**env),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    assert process.stdout is not None
    first_line = process.stdout.readline()
    moved_early = git_calls.exists()
    os.close(lock)
    process.communicate(timeout=120)

    assert "waiting" in first_line
    assert not moved_early
    assert process.returncode == 0
    assert "checkout" in git_calls.read_text()
    assert running.versions() == _all_on("v2")
