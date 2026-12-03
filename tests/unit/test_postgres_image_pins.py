import configparser
from pathlib import Path
import re
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load(relative_path: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(
        (PROJECT_ROOT / relative_path).read_text(encoding="utf-8")
    )
    return loaded


def _dockerfile_base_image() -> str:
    dockerfile = (PROJECT_ROOT / "infra/postgres/Dockerfile").read_text(
        encoding="utf-8"
    )
    match = re.search(r"^FROM (postgres:\S+)$", dockerfile, re.MULTILINE)
    assert match is not None
    return match.group(1)


def _major(image: str) -> str:
    match = re.fullmatch(r"postgres:(\d+)-\S+", image)
    assert match is not None, image
    return match.group(1)


def test_ci_postgres_service_runs_the_dockerfile_base_image() -> None:
    """A Dependabot bump of the Dockerfile alone once left CI testing the previous
    major while every compose stack ran the new one."""
    ci = _load(".github/workflows/_ci.yml")["jobs"]["integration-tests"]["services"][
        "postgres"
    ]["image"]

    assert ci == _dockerfile_base_image()


def test_image_tags_and_data_paths_name_the_dockerfile_major() -> None:
    """The built image tags and PGDATA carry the major version, so a stale one reads
    as a server of another version, and pgBackRest's pg1-path must equal PGDATA."""
    major = _major(_dockerfile_base_image())
    deployed = _load("infra/docker-compose.yml")["services"]
    local_test = _load("infra/docker-compose.test.yml")["services"]["postgres"]
    smoke = _load("infra/backup/smoke/docker-compose.yml")["services"]["postgres"]
    pgbackrest = configparser.ConfigParser()
    pgbackrest.read(PROJECT_ROOT / "infra/backup/pgbackrest.conf", encoding="utf-8")
    data_path = f"/var/lib/postgresql/{major}/main"

    assert deployed["postgres"]["image"].endswith(f":{major}")
    assert deployed["backup"]["image"] == deployed["postgres"]["image"]
    assert local_test["image"].endswith(f":{major}")
    assert deployed["postgres"]["environment"]["PGDATA"] == data_path
    assert local_test["environment"]["PGDATA"] == data_path
    assert smoke["environment"]["PGDATA"] == data_path
    assert pgbackrest["main"]["pg1-path"] == data_path
