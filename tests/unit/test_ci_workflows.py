import os
from pathlib import Path
import re
import subprocess
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
GITHUB = PROJECT_ROOT / ".github"
WORKFLOWS = GITHUB / "workflows"
CI = yaml.safe_load((WORKFLOWS / "_ci.yml").read_text(encoding="utf-8"))["jobs"]
CD = yaml.safe_load((WORKFLOWS / "_deploy.yml").read_text(encoding="utf-8"))["jobs"]
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.DOTALL)
# Contexts carrying text whoever names a branch or tag, opens a pull request or
# dispatches a run can choose.
FREE_TEXT = re.compile(r"github\.(ref|ref_name|head_ref|base_ref|event\.)|inputs\.")


def _steps() -> list[tuple[str, dict[str, Any]]]:
    found = []
    for path in [*WORKFLOWS.glob("*.yml"), *GITHUB.glob("actions/*/action.yml")]:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        jobs = list(document.get("jobs", {}).values()) + [document.get("runs", {})]
        for job in jobs:
            found += [(path.name, step) for step in job.get("steps", [])]
    return found


def test_no_script_interpolates_text_a_caller_controls() -> None:
    """`${{ }}` is pasted into the script before the shell parses it, so a tag
    named `v1$(...)` would run with the job's token. An environment variable is
    never parsed as code."""
    scripts = [(name, step["run"]) for name, step in _steps() if "run" in step]

    assert scripts
    for name, script in scripts:
        for expression in EXPRESSION.findall(script):
            assert not FREE_TEXT.search(expression), f"{name}: {expression}"


@pytest.mark.parametrize("caller", ["prod_ci.yml", "stage_ci.yml"])
def test_a_pull_request_gets_no_package_write_and_no_secret(caller: str) -> None:
    document = yaml.safe_load((WORKFLOWS / caller).read_text(encoding="utf-8"))
    job = document["jobs"]["ci"]

    assert "secrets" not in job
    assert job["with"]["push_image"] == "${{ github.event_name == 'push' }}"
    for name, called in CI.items():
        if called.get("permissions", {}).get("packages") == "write":
            assert re.search(r"&& inputs\.push_image \}\}$", called["if"]), name


def test_a_pull_request_proves_the_image_before_its_tree_is_recorded() -> None:
    """A tree recorded as passed skips every check on the push that lands it."""
    job = CI["image-check"]
    scripts = "\n".join(step.get("run", "") for step in job["steps"])

    assert job["permissions"] == {"contents": "read"}
    assert "!inputs.push_image" in job["if"]
    assert "import src.main.web, taskiq_worker.app" in scripts
    assert "image-check" in CI["record-pass"]["needs"]


def test_cd_reads_the_name_of_the_job_that_pushes_the_image() -> None:
    script = (GITHUB / "scripts/deploy_gate.sh").read_text(encoding="utf-8")
    match = re.search(r'endswith\("([^"]+)"\)', script)

    assert match
    names = [job["name"] for job in CI.values() if job["name"].endswith(match[1])]
    assert names == [CI["build-and-push"]["name"]]


def test_the_gate_waits_outside_the_deploy_queue() -> None:
    """The queue keeps one pending run. A documentation commit's run would replace
    the code deploy waiting there, and then have nothing to deploy."""
    assert "concurrency" not in CD["gate"]
    assert CD["deploy"]["needs"] == "gate"
    assert CD["deploy"]["concurrency"] == {
        "group": "deploy-${{ inputs.environment }}",
        "cancel-in-progress": False,
    }
    assert "needs.gate.outputs.deploy == 'true'" in CD["deploy"]["if"]


@pytest.mark.parametrize("job", ["deploy", "gate-alert"])
def test_a_telegram_failure_does_not_fail_the_run(job: str, tmp_path: Path) -> None:
    """A red run after a deploy that worked sends someone to roll it back."""
    [script] = [
        step["run"]
        for step in CD[job]["steps"]
        if step.get("name") == "Telegram notification"
    ]
    curl = tmp_path / "curl"
    curl.write_text("#!/bin/sh\nexit 22\n")
    curl.chmod(0o755)

    result = subprocess.run(
        ["bash", "-e", "-c", EXPRESSION.sub("x", script)],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout


def test_dependabot_waits_and_leaves_the_postgres_major_alone() -> None:
    """A hijacked release is usually pulled within days. A new PostgreSQL major
    cannot start on the old data directory, so it is never a routine bump."""
    updates = yaml.safe_load((GITHUB / "dependabot.yml").read_text(encoding="utf-8"))[
        "updates"
    ]

    assert all(update["cooldown"]["default-days"] >= 7 for update in updates)
    [postgres] = [u for u in updates if u["directory"] == "/infra/postgres"]
    assert postgres["ignore"] == [
        {
            "dependency-name": "postgres",
            "update-types": ["version-update:semver-major"],
        }
    ]
