import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = PROJECT_ROOT / ".github/scripts"
CLASSIFY_ACTION = PROJECT_ROOT / ".github/actions/docs-only-change/action.yml"
DEPLOY_WORKFLOW = PROJECT_ROOT / ".github/workflows/_deploy.yml"
RUNS = "repos/acme/app/actions/workflows/prod_ci.yml/runs"
LATER_RUNS = "repos/acme/app/actions/workflows/77/runs"
BUILD_JOB = "ci / Build & push image"

# Answers each endpoint with the next of its canned answers, the last one repeating,
# and runs the caller's own --jq over it. A null answer is a failing API call, a
# list is an answer in pages, of which only --paginate reads past the first.
GH_STUB = f"""#!{sys.executable}
import json, os, pathlib, subprocess, sys
arguments = sys.argv[1:]
root = pathlib.Path(os.environ["GH_STUB_ROOT"])
with (root / "calls").open("a") as calls:
    calls.write(json.dumps(arguments) + "\\n")
endpoint = next(a for a in arguments if a.startswith("repos/")).split("?")[0]
answers = json.loads((root / "answers.json").read_text())
pages = answers[endpoint]
page = pages[0]
if len(pages) > 1:
    pages.pop(0)
    (root / "answers.json").write_text(json.dumps(answers))
if page is None:
    print('{{"message": "Server Error"}}')
    sys.exit(1)
query = arguments[arguments.index("--jq") + 1]
parts = page if isinstance(page, list) else [page]
for part in parts if "--paginate" in arguments else parts[:1]:
    subprocess.run(["jq", "-r", query], input=json.dumps(part), text=True, check=True)
"""


class Runner:
    """The scripts under a stub `gh`, in a real repository."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.repository = root / "repository"
        self.repository.mkdir()
        stubs = root / "stubs"
        stubs.mkdir()
        for name, body in {"gh": GH_STUB, "sleep": "#!/bin/sh\n"}.items():
            (stubs / name).write_text(body)
            (stubs / name).chmod(0o755)
        self.env = {
            "PATH": f"{stubs}:{os.environ['PATH']}",
            "HOME": str(root),
            "GH_STUB_ROOT": str(root),
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
            "GITHUB_REPOSITORY": "acme/app",
            "GITHUB_REF_NAME": "main",
            "GITHUB_WORKFLOW_REF": "acme/app/.github/workflows/prod_ci.yml@refs/heads/main",
        }
        self.git("init", "--quiet", "--initial-branch=main")

    def git(self, *arguments: str) -> str:
        return subprocess.run(
            ["git", *arguments],
            cwd=self.repository,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, path: str) -> str:
        file = self.repository / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(path)
        self.git("add", ".")
        self.git("commit", "--quiet", "-m", path)
        return self.git("rev-parse", "HEAD")

    def answer(self, answers: dict[str, list[Any]]) -> None:
        (self.root / "answers.json").write_text(json.dumps(answers))

    def calls(self) -> list[list[str]]:
        return [json.loads(line) for line in (self.root / "calls").open()]

    def run(self, script: str, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(SCRIPTS / script)],
            cwd=self.repository,
            env=self.env | env,
            capture_output=True,
            text=True,
        )

    def docs_only(self, base: str, head: str) -> str:
        """The verdict of the composite action's own shell."""
        action = yaml.safe_load(CLASSIFY_ACTION.read_text(encoding="utf-8"))
        output = self.root / "output"
        output.write_text("")
        classifier = self.repository / "scripts/ops/docs_only_change.py"
        classifier.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(PROJECT_ROOT / "scripts/ops/docs_only_change.py", classifier)
        subprocess.run(
            ["bash", "-c", action["runs"]["steps"][0]["run"]],
            cwd=self.repository,
            env=self.env
            | {
                "BASE": base,
                "HEAD": head,
                "GITHUB_OUTPUT": str(output),
                "GITHUB_WORKSPACE": str(self.repository),
            },
            check=True,
            capture_output=True,
        )
        return output.read_text().strip()


@pytest.fixture
def runner(tmp_path: Path) -> Runner:
    return Runner(tmp_path)


def _runs(*runs: dict[str, Any]) -> dict[str, Any]:
    return {"workflow_runs": list(runs)}


def _jobs(conclusion: str | None) -> dict[str, Any]:
    return {
        "jobs": [
            {"name": "ci / Build image", "conclusion": "skipped"},
            {"name": BUILD_JOB, "conclusion": conclusion},
        ]
    }


def _jobs_of(run_id: int, attempt: int = 1) -> str:
    return f"repos/acme/app/actions/runs/{run_id}/attempts/{attempt}/jobs"


def test_a_docs_commit_does_not_hide_code_whose_run_was_cancelled(
    runner: Runner,
) -> None:
    """Compared with the commit before it, the second push is documentation only:
    CI went green and the cancelled code was never built or deployed."""
    built = runner.commit("src/one.py")
    cancelled = runner.commit("src/two.py")
    head = runner.commit("docs/guide.md")
    runner.answer({RUNS: [_runs({"head_sha": built})]})

    base = runner.run("push_base.sh", GITHUB_SHA=head)

    assert base.stdout.strip() == built
    assert runner.docs_only(built, head) == "docs_only=false"
    assert runner.docs_only(cancelled, head) == "docs_only=true"


def test_the_base_is_a_successful_push_run_of_the_calling_workflow(
    runner: Runner,
) -> None:
    """Without the filters a pull request, a failed run or the other environment's
    workflow would vouch for code nothing built."""
    head = runner.commit("src/one.py")
    runner.answer({RUNS: [_runs({"head_sha": head})]})

    runner.run("push_base.sh", GITHUB_SHA=head)

    [call] = runner.calls()
    assert {"branch=main", "event=push", "status=success"} <= set(call)
    assert call[call.index("--method") + 1] == "GET"


@pytest.mark.parametrize("page", [None, {"workflow_runs": []}], ids=["error", "none"])
def test_no_readable_run_means_everything_runs(
    runner: Runner, page: dict[str, Any] | None
) -> None:
    runner.commit("src/one.py")
    head = runner.commit("docs/guide.md")
    runner.answer({RUNS: [page]})

    base = runner.run("push_base.sh", GITHUB_SHA=head)

    assert (base.returncode, base.stdout) == (0, "")
    assert runner.docs_only("", head) == "docs_only=false"


def test_a_base_off_the_history_is_ignored(runner: Runner) -> None:
    """After a force push the last successful run is on commits the branch dropped,
    present in the clone or not."""
    root = runner.commit("src/one.py")
    dropped = runner.commit("src/two.py")
    runner.git("reset", "--quiet", "--hard", root)
    head = runner.commit("docs/guide.md")

    for base in (dropped, "f" * 40):
        runner.answer({RUNS: [_runs({"head_sha": base})]})
        result = runner.run("push_base.sh", GITHUB_SHA=head)
        assert (result.returncode, result.stdout) == (0, "")


TRIGGERING_RUN = {
    "RUN_ID": "10",
    "RUN_ATTEMPT": "2",
    "RUN_NUMBER": "5",
    "WORKFLOW_ID": "77",
    "BRANCH": "main",
    "HEAD_SHA": "0123456789ab" + "c" * 28,
}


def _gate(runner: Runner, answers: dict[str, list[Any]]) -> tuple[int, str]:
    runner.answer(answers)
    result = runner.run("deploy_gate.sh", **TRIGGERING_RUN)
    return result.returncode, result.stdout.strip()


def _run(run_id: int, number: int) -> dict[str, Any]:
    return {
        "id": run_id,
        "run_number": number,
        "run_attempt": 1,
        "head_sha": f"{run_id:040x}",
    }


def test_the_latest_built_run_deploys(runner: Runner) -> None:
    answers = {
        _jobs_of(10, 2): [_jobs("success")],
        LATER_RUNS: [_runs(_run(10, 5), _run(9, 4))],
    }

    assert _gate(runner, answers) == (0, "true")
    assert {"branch=main", "event=push", "status=success"} <= set(runner.calls()[-1])


def test_the_build_job_is_found_on_a_later_page(runner: Runner) -> None:
    answers = {
        _jobs_of(10, 2): [[{"jobs": []}, _jobs("success")]],
        LATER_RUNS: [_runs()],
    }

    assert _gate(runner, answers) == (0, "true")


def test_a_run_that_skipped_the_build_deploys_nothing(runner: Runner) -> None:
    assert _gate(runner, {_jobs_of(10, 2): [_jobs("skipped")]}) == (0, "false")


def test_an_older_run_does_not_deploy_over_a_later_build(runner: Runner) -> None:
    """Re-running last week's CI used to put last week's code on the server. A
    documentation-only run in between must not end the search."""
    answers = {
        _jobs_of(10, 2): [_jobs("success")],
        LATER_RUNS: [_runs(_run(12, 7), _run(11, 6), _run(10, 5))],
        _jobs_of(12): [_jobs("skipped")],
        _jobs_of(11): [_jobs("success")],
    }

    assert _gate(runner, answers) == (0, "false")
    # A blank dispatch would build the tag from the branch head instead.
    said = runner.run("deploy_gate.sh", **TRIGGERING_RUN).stderr
    assert "on branch main with image_tag=sha-0123456789ab" in said


def test_a_later_documentation_run_does_not_stop_the_deploy(runner: Runner) -> None:
    """That run built nothing and deploys nothing, so refusing here would lose the
    code for good."""
    answers = {
        _jobs_of(10, 2): [_jobs("success")],
        LATER_RUNS: [_runs(_run(11, 6), _run(10, 5))],
        _jobs_of(11): [_jobs("skipped")],
    }

    assert _gate(runner, answers) == (0, "true")


def test_an_answer_without_the_build_job_is_asked_again(runner: Runner) -> None:
    answers = {
        _jobs_of(10, 2): [{"jobs": []}, None, _jobs(None), _jobs("success")],
        LATER_RUNS: [_runs()],
    }

    assert _gate(runner, answers) == (0, "true")


@pytest.mark.parametrize(
    "answers",
    [
        {_jobs_of(10, 2): [{"jobs": []}]},
        {_jobs_of(10, 2): [_jobs("success")], LATER_RUNS: [None]},
        {
            _jobs_of(10, 2): [_jobs("success")],
            LATER_RUNS: [_runs(_run(11, 6))],
            _jobs_of(11): [None],
        },
    ],
    ids=["no-build-job", "runs-unreadable", "later-run-unreadable"],
)
def test_an_unknown_answer_fails_instead_of_deciding(
    runner: Runner, answers: dict[str, list[Any]]
) -> None:
    """A green run that deployed nothing goes unnoticed."""
    returncode, output = _gate(runner, answers)

    assert returncode != 0
    assert output == ""


def test_a_missing_build_job_names_the_tag_to_dispatch(runner: Runner) -> None:
    runner.answer({_jobs_of(10, 2): [{"jobs": []}]})

    said = runner.run("deploy_gate.sh", **TRIGGERING_RUN).stderr

    assert "on branch main with image_tag=sha-0123456789ab" in said


@pytest.mark.parametrize(("later_build", "expected"), [("skipped", 0), ("success", 1)])
def test_a_deploy_that_waited_too_long_stops(
    runner: Runner, later_build: str, expected: int
) -> None:
    """The gate answered before a reviewer let the job start. The script is read
    from the default branch, because the deployed commit may predate it."""
    deployed = runner.commit("src/one.py")
    script = runner.repository / ".github/scripts/deploy_gate.sh"
    script.parent.mkdir(parents=True)
    shutil.copy(SCRIPTS / "deploy_gate.sh", script)
    default_branch = runner.commit("src/two.py")
    runner.git("checkout", "--quiet", deployed)
    runner.answer(
        {
            _jobs_of(10, 2): [_jobs("success")],
            LATER_RUNS: [_runs(_run(11, 6))],
            _jobs_of(11): [_jobs(later_build)],
        }
    )
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text(encoding="utf-8"))
    [step] = [
        step["run"]
        for step in workflow["jobs"]["deploy"]["steps"]
        if step.get("name") == "Check that no newer image was built meanwhile"
    ]

    result = subprocess.run(
        ["bash", "-eo", "pipefail", "-c", step],
        cwd=runner.repository,
        env=runner.env
        | TRIGGERING_RUN
        | {
            "GITHUB_SHA": default_branch,
            "RUNNER_TEMP": str(runner.root),
            "GITHUB_OUTPUT": str(runner.root / "output"),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == expected, result.stderr
    output = runner.root / "output"
    said = output.read_text() if output.exists() else ""
    assert said == ("superseded=true\n" if expected else "")
