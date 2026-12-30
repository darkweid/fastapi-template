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
PRE_COMMIT = yaml.safe_load(
    (PROJECT_ROOT / ".pre-commit-config.yaml").read_text(encoding="utf-8")
)["repos"]
# Every job but the ones that publish what the checks produced.
CHECKS = set(CI) - {"carry-coverage", "record-pass", "build-and-push"}
ACCESS = {"none": 0, "read": 1, "write": 2}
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


def test_the_deploy_has_time_left_after_it_waited_for_another_one() -> None:
    """Cut off in the middle, it leaves the box between two versions."""
    [script] = [s["run"] for s in CD["deploy"]["steps"] if s.get("id") == "deploy"]
    [wait] = re.findall(r"flock -w (\d+)", script)

    assert CD["deploy"]["timeout-minutes"] * 60 >= int(wait) + 30 * 60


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


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    [step] = [step for step in job["steps"] if step.get("name") == name]
    return step


def test_a_pull_request_proves_the_image_before_its_tree_is_recorded() -> None:
    """A tree recorded as passed skips every check on the push that lands it."""
    job = CI["image-check"]
    scripts = "\n".join(step.get("run", "") for step in job["steps"])

    assert job["permissions"] == {"contents": "read"}
    assert "!inputs.push_image" in job["if"]
    assert "import src.main.web, taskiq_worker.app" in scripts
    assert "||" not in scripts
    assert _step(job, "Build without pushing")["with"]["push"] is False


def test_nothing_is_recorded_or_published_before_every_check() -> None:
    """`record-pass` lets later pushes of the tree skip all of these."""
    assert set(CI["record-pass"]["needs"]) == CHECKS
    assert set(CI["build-and-push"]["needs"]) == CHECKS - {"image-check"}


def test_a_push_is_classified_against_the_last_successful_run() -> None:
    """With `github.event.before` a docs commit hides the code of a cancelled run."""
    job = CI["changes"]
    base = _step(job, "Find the commit this push is compared with")

    assert job["steps"][0]["with"]["fetch-depth"] == 0
    assert "$(.github/scripts/push_base.sh)" in base["run"]
    assert 'echo "sha=${base}" >> "$GITHUB_OUTPUT"' in base["run"]
    assert _step(job, "Classify the changed paths")["with"]["base"].endswith(
        f"|| steps.{base['id']}.outputs.sha }}}}"
    )


def test_gitleaks_scans_the_whole_history_with_a_verified_binary() -> None:
    job = CI["gitleaks"]
    install = _step(job, "Install Gitleaks")["run"].splitlines()

    assert job["steps"][0]["with"]["fetch-depth"] == 0
    assert any(line.endswith("| sha256sum --check --strict") for line in install)
    run = _step(job, "Run Gitleaks")["run"]
    assert "--config .gitleaks.toml --log-opts=HEAD " in run
    assert "||" not in run


@pytest.mark.parametrize(
    ("hook_id", "path"),
    [
        ("bandit", "src/main/web.py"),
        ("bandit", "scripts/ops/check_env.py"),
        ("bandit", "migrations/env.py"),
        ("migration-heads", "migrations/versions/0001_init.py"),
    ],
)
def test_lint_runs_the_checks_that_have_no_job(hook_id: str, path: str) -> None:
    [hook] = [h for repo in PRE_COMMIT for h in repo["hooks"] if h["id"] == hook_id]

    assert re.search(hook["files"], path)


@pytest.mark.parametrize(
    ("caller", "called"),
    [
        ("prod_ci.yml", "_ci.yml"),
        ("stage_ci.yml", "_ci.yml"),
        ("prod_deploy.yml", "_deploy.yml"),
        ("stage_deploy.yml", "_deploy.yml"),
    ],
)
def test_a_caller_grants_what_the_called_workflow_asks(
    caller: str, called: str
) -> None:
    """A called workflow holds no more than its caller, and GitHub refuses to
    start one that asks for more."""
    [job] = yaml.safe_load((WORKFLOWS / caller).read_text(encoding="utf-8"))[
        "jobs"
    ].values()
    document = yaml.safe_load((WORKFLOWS / called).read_text(encoding="utf-8"))

    for asked in [document, *document["jobs"].values()]:
        for scope, access in asked.get("permissions", {}).items():
            granted = job["permissions"].get(scope, "none")
            assert ACCESS[granted] >= ACCESS[access], scope


@pytest.mark.parametrize(
    ("condition", "clauses"),
    [
        (
            CD["gate"]["if"],
            {
                "github.event_name == 'workflow_run'",
                "github.event.workflow_run.conclusion == 'success'",
                "github.event.workflow_run.event == 'push'",
                "github.event.workflow_run.head_branch == inputs.branch",
            },
        ),
        (CD["gate-alert"]["if"], {"!cancelled()", "needs.gate.result == 'failure'"}),
        (
            CD["deploy"]["if"],
            {
                "!cancelled()",
                "(github.event_name == 'workflow_dispatch' || "
                "needs.gate.outputs.deploy == 'true')",
            },
        ),
        (
            _step(CD["deploy"], "Check that no newer image was built meanwhile")["if"],
            {"github.event_name != 'workflow_dispatch'"},
        ),
    ],
    ids=["gate", "gate-alert", "deploy", "recheck"],
)
def test_a_cd_condition_keeps_every_clause(condition: str, clauses: set[str]) -> None:
    """A lost clause deploys a failed or foreign run; a lost `!cancelled()` skips
    every dispatch, whose gate was skipped."""
    expression = condition.removeprefix("${{").removesuffix("}}")

    assert {clause.strip() for clause in expression.split("&&")} == clauses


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


def _notification(job: str, tmp_path: Path, **env: str) -> str:
    """The message the job's Telegram step hands to curl."""
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    curl.chmod(0o755)
    script = _step(CD[job], "Telegram notification")["run"]

    result = subprocess.run(
        ["bash", "-e", "-c", EXPRESSION.sub("x", script)],
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"} | env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout


def test_a_superseded_deploy_is_not_reported_as_failed(tmp_path: Path) -> None:
    assert _step(CD["deploy"], "Telegram notification")["env"]["SUPERSEDED"] == (
        "${{ steps.newer.outputs.superseded }}"
    )
    message = _notification(
        "deploy", tmp_path, ENVIRONMENT="production", SUPERSEDED="true"
    )

    assert "SUPERSEDED" in message
    assert "FAILED" not in message


def test_the_undecided_alert_names_the_dispatch_that_deploys(tmp_path: Path) -> None:
    """A blank tag means the head of the selected ref: `main` by default, and
    perhaps a documentation commit without an image."""
    message = _notification(
        "gate-alert", tmp_path, BRANCH="stage", HEAD_SHA="0123456789ab" + "c" * 28
    )

    assert "on branch stage with image_tag=sha-0123456789ab" in message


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
