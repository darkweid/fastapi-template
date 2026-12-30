# Contributing and CI/CD

## How to Contribute
1. Branch from `main`: `git checkout -b feat/your-feature`.
2. Install the hooks once: `pre-commit install`. They run on each commit, and `make lint` runs all of them over every file.
3. Run `make lint` and `make test`. How tests are written and run: [tests/TEST_GUIDE.md](../../tests/TEST_GUIDE.md).
4. Open a pull request with a [Conventional Commits](https://www.conventionalcommits.org) title and a clear description. A squash merge makes them the commit message.

Hook revisions are bumped monthly by a workflow ([below](#pre-commit-autoupdate-githubworkflowspre-commit-autoupdateyml)); by hand, `pre-commit autoupdate`. `pre-commit clean` rebuilds a broken hook environment.

### Security checks on your machine
Bandit is part of `make lint`. The rest runs in CI and needs its own tools locally:

```bash
pip-audit -r infra/requirements/base.txt -r infra/requirements/dev.txt -r infra/requirements/prod.txt
pip-audit -r infra/requirements/ansible.txt   # apart: its pins conflict with dev.txt
gitleaks detect --source .
```

## CI/CD Pipelines (GitHub Actions)

### CI (`.github/workflows/_ci.yml`)
- Every third-party action is pinned to a full commit SHA with the release it is in a trailing comment (`uses: actions/checkout@<sha> # v7.0.1`): a tag can be moved to other code, a commit cannot. Dependabot's `github-actions` updates bump the SHA and the comment together; pin a new action the same way.
- All the jobs live in `_ci.yml`, a `workflow_call` workflow. Two thin callers bind it to a branch and a name: `prod_ci.yml` (*CI (prod)*, push and pull request on `main`, moving tag `latest`) and `stage_ci.yml` (*CI (stage)*, push and pull request on `stage`, moving tag `stage`). Edit the pipeline in `_ci.yml`; the callers only carry the trigger, the `push_image` / `moving_tag` inputs and the concurrency group. The `stage` branch does not exist in the template, so *CI (stage)* stays dormant until a fork creates it.
- CD subscribes to a caller's workflow **name** (`workflows: ["CI (prod)"]`), so renaming a caller silently stops its deploys.
- A change where every path is documentation (`*.md` at any depth, `docs/`, `LICENSE`) runs only the `changes` gate, `lint` and `gitleaks`, and does not deploy; a push also carries the coverage report forward. On a private fork that is about 3 billed minutes instead of about 25. `lint` stays because several of its hooks apply to markdown: without it a documentation change could merge a violation that fails the next code change. The gate asks `scripts/ops/docs_only_change.py` through `.github/actions/docs-only-change`. The rule treats everything it does not name as code, because a wrong `true` reads as a green PR with nothing run (GitHub counts a skipped job as a passing required check). Widen it there, together with a case in `tests/unit/scripts/ops/test_docs_only_change.py`. A pull request is compared with its base branch. A push is compared with the head of the last successful push run of the same workflow on that branch (`.github/scripts/push_base.sh`), so a documentation commit cannot hide code whose own run was cancelled or failed. With no such run, one that is no longer in the branch's history, or an API error, everything runs.
- A tree is checked once. When every check runs and passes, `record-pass` uploads an artifact named `ci-passed-<tree id>` (a documentation-only change, whose checks were skipped, records nothing); on a push, the `changes` gate looks that name up for the pushed commit's tree and, if a run of this repository's own branches recorded it, skips every check except `gitleaks`, which scans the whole history rather than the tree, and lets `build-and-push` run. A squash merge of a pull request tested against the current base has exactly that tree, and so does a fast-forward of another branch to an already-checked commit. If the base moved after the pull request's last run, the tree differs and the push runs everything. Markers live 30 days; the lookup needs `actions: read`, granted by both callers.
- Coverage follows the same tree. `Unit tests` keeps its `coverage.xml` as a `coverage-<tree id>` artifact. On a push whose checks the gate skips (an already-checked tree, or a documentation-only change), `changes` looks for the report of the nearest first-parent commit whose tree was tested, walking back only past documentation-only commits, and `carry-coverage` uploads it to Coveralls for the pushed commit and saves it again under the pushed tree. When there is none to carry - a code commit without a report, a report expired after 30 days, an API error - `Unit tests` runs on that push instead. Either way every pushed commit gets a Coveralls build, which is what a pull request's coverage change is computed against ("No base build found" otherwise).
- Callers pass no secrets: CI runs third-party actions on every push and pull request, and needs only the automatic `GITHUB_TOKEN`.
- Caching: venv by `infra/requirements/dev.txt` hash, pre-commit, deps.
- Quality: `make lint`, which includes Bandit and the single Alembic head check.
- Tests: generates `.env` from example and runs `make test-cov`.
- Security: `pip-audit` and `gitleaks` have jobs of their own.
- `pip-audit` checks the pinned `base.txt`, `dev.txt` and `prod.txt` of `infra/requirements/`, and `ansible.txt` in a call of its own. It runs unfiltered: an advisory that cannot be fixed yet gets an explicit `--ignore-vuln` in the workflow, with the reason next to the flag.
- `gitleaks` scans every commit reachable from the checked-out one and relies on a narrow repo allowlist only for known example/test placeholders. A secret that was committed fails every later run: revoke it, then add the fingerprint from the job's log to `.gitleaksignore`. CI downloads the release binary; bump `GITLEAKS_VERSION` and `GITLEAKS_SHA256` in `_ci.yml` together, from the release's `checksums.txt`, since Dependabot does not see them.
- On a pull request the `Build image` job builds `infra/docker/Dockerfile` without pushing it and imports `src.main.web` and `taskiq_worker.app` inside the image. It holds no `packages: write`.
- On a push (never on a pull request) the `build-and-push` job builds `infra/docker/Dockerfile` and pushes it to GHCR as `sha-<12>` plus the caller's moving tag — `latest` from prod, `stage` from stage — with buildx layer caching and an `org.opencontainers.image.revision` label. The image is built here so a broken Dockerfile fails in CI, not halfway through a production deploy. A staging build never moves `latest`.

### CD (`.github/workflows/_deploy.yml`)
- Same split: `_deploy.yml` holds the deploy, `prod_deploy.yml` (*CD (prod)*) and `stage_deploy.yml` (*CD (stage)*) bind it to a GitHub Environment (`production` / `staging`) and to the branch its `workflow_run` trigger accepts (`main` / `stage`).
- Off until you opt in with `PROD_DEPLOY_ENABLED` or `STAGE_DEPLOY_ENABLED` ([Variables and secrets](#variables-and-secrets)). Without the gate a fresh fork would fail a deploy against unset SSH secrets on every merge.
- `workflow_run` always executes the copy of the caller that sits on the default branch, so an edit to `prod_deploy.yml` or `stage_deploy.yml` takes effect only once it is merged into `main`. The CI callers run from their own branch.
- Runs after its CI caller succeeds on a push to that branch, and pulls the exact `sha-` image that run produced — the server never builds.
- The `gate` job (`.github/scripts/deploy_gate.sh`) deploys only when the triggering CI run's `Build & push image` job succeeded, read from that run attempt's jobs (`actions: read`); a skipped build means there is no `sha-` tag to pull. It also refuses a run when a later push run on the branch built an image, so re-running an old CI or CD run does not put old code over new. It counts only runs whose current status is success: after a deployed run is re-run and fails, a re-run of an older run deploys again. To go back on purpose, run CD by hand with `image_tag`. The gate sits outside the `deploy-<environment>` queue, which keeps one pending run: a documentation commit would otherwise replace a waiting code deploy. If GitHub's answer does not say whether an image exists, the gate fails and sends a Telegram message naming the branch and `image_tag` to run CD with. That message comes from a job bound to the environment, so the environment's required reviewers and wait timer hold it back too. The deploy job asks the gate's question again when its turn comes. CD does not classify the commit itself: CI judges the whole push, and a second opinion about the last commit alone disagreed whenever a multi-commit push ended with documentation. A `workflow_dispatch` is never gated.
- Server access, Telegram tokens and `APP_DIR` come from the job's environment, so a staging key cannot reach production. Missing SSH secrets and an unset `APP_DIR` are named in an error before anything connects, instead of surfacing as an opaque `ssh` failure. The job takes `permissions: contents: read`, `actions: read` and `packages: read` and nothing more: it authenticates over SSH from secrets, and the workflow token checks the code out, reads the triggering run's jobs and pulls the image from GHCR (logged in on the server only for the length of the deploy). Both CD callers grant the same three, the ceiling for the called workflow.
- On the server it checks out the deployed commit and runs `infra/deploy/deploy.sh` with `BUILD=0`, which pulls the image. What the script does, and how it rolls back: [infra.md](infra.md#deployment-notes).
- `concurrency: deploy-<environment>` with `cancel-in-progress: false` — two merges never run two migrations against one database at once, and the two environments queue independently.
- SSH host keys come from the `SSH_KNOWN_HOSTS` secret; the pipeline does not keyscan at runtime and does not disable host key checking.
- By hand: Actions tab → *CD (prod)* → *Run workflow*, or `gh workflow run prod_deploy.yml`. The optional `image_tag` names an image CI already pushed; blank means `sha-<12>` of the dispatched commit, `main` HEAD unless another ref is picked, and a documentation commit has no image. The same gate variable and queue apply. `stage_deploy.yml` works the same, but its ref selector also defaults to `main`: pick `stage`, or a blank `image_tag` deploys `main` HEAD to staging.
- Notifications: Telegram with status, duration, pipeline link. A message that cannot be sent is a warning and does not fail the run.

### Release (`.github/workflows/release.yml`)
- Pushing a `vX.Y.Z` tag publishes the image under that tag and opens a GitHub Release with generated notes and the image digest.
- Build once, promote many: the release does **not** rebuild. `docker buildx imagetools create` copies the `sha-<12>` image CI already built for that commit onto the `vX.Y.Z` tag, by digest and inside the registry, so `vX.Y.Z` is bit-for-bit the artifact CI tested and CD deployed. A rebuild would run the same code on whatever base layers exist today.
- Because the digest is preserved, the version lives in the tag and the release, not in an image label — rewriting a label would change the config blob and therefore the digest.
- Tag a commit on `main` that passed CI. A tag off a branch (or predating the build job) has no `sha-` image, and the workflow fails with an error rather than build one: an image built there would publish code no check ran on. It never pushes `sha-<12>`, which CI owns.
- Releases publish images only. Deployment still follows `main`; to run a release image, deploy it explicitly with `make deploy-image APP_IMAGE=ghcr.io/<owner>/<repo>:vX.Y.Z`.

### Pre-commit Autoupdate (`.github/workflows/pre-commit-autoupdate.yml`)
- Runs monthly (3rd of the month, `06:20 UTC`) and can be triggered manually (`workflow_dispatch`).
- Updates hook revisions in `.pre-commit-config.yaml` via `pre-commit autoupdate`.
- Re-pins the mypy hook rev and `mypy.additional_dependencies` from `infra/requirements/dev.txt`, and the bandit hook rev from `infra/requirements/security.txt`, in `.pre-commit-config.yaml` via `scripts/ops/sync_precommit_deps.py`.
- Validates resulting config with `pre-commit validate-config`.
- Creates an autoupdate PR from a timestamped branch (`chore/pre-commit-autoupdate-*`) with labels `dependencies`, `ci`.
- When a new autoupdate PR is created, closes superseded open autoupdate PRs and tries to delete their branches.
- If posting a "superseded" comment fails, the workflow still proceeds to close the superseded PR.

### Required checks and branch rules
Set these up once in *Settings*; nothing in the repository creates them.

- *Rules → Rulesets*, for `main` (and `stage`): require a pull request and these checks: `ci / Changed paths`, `ci / Lint`, `ci / Unit tests`, `ci / Integration tests`, `ci / Backup smoke`, `ci / pip-audit`, `ci / Gitleaks`, `ci / Build image`. A job a documentation-only change skips counts as passed. Never require the `Ansible` jobs: that workflow is path-filtered, and a required check that never starts blocks the merge.
- *Environments → production → Deployment branches and tags*: *Selected branches*, `main` only. Without this rule a workflow on any branch can name the environment and read its secrets.
- *Environments → staging*: allow `main` and `stage`. A `workflow_run` deploy runs on the default branch whatever branch CI ran on, so with `stage` alone every automatic staging deploy is refused.

### Variables and secrets
CI and Release need none: both authenticate to GHCR with the automatic `GITHUB_TOKEN`. The deploy reads its values from a GitHub Environment, `production` or `staging` (*Settings → Environments*), one set per server, so a staging key cannot reach production. The two gates are repository variables (*Settings → Secrets and variables → Actions → Variables*), because a job-level `if` runs before the environment resolves and would read an environment variable as empty.

| Name | Where | What it is |
| --- | --- | --- |
| `PROD_DEPLOY_ENABLED`, `STAGE_DEPLOY_ENABLED` | Repository variable | `true` turns that CD on; until then it is skipped. |
| `APP_DIR` | Environment variable | Deploy directory on the server, e.g. `/srv/app`. |
| `SSH_PORT` | Environment variable, optional | The server's SSH port when it is not 22. |
| `SSH_PRIVATE_KEY` | Environment secret | The private half of the CD key. |
| `SSH_USER`, `SERVER_IP`, `SSH_KNOWN_HOSTS` | Environment secret | `deploy`, the address and the host keys. `make server-provision` prints them, read from the server over a connection you verified. |
| `ALERT_BOT_TOKEN`, `ALERT_CHAT_ID` | Environment secret | Telegram notifications. The message names its environment, so both may share a chat. |
| `PRECOMMIT_BOT_TOKEN` | Repository secret, optional | Lets the autoupdate workflow open pull requests that trigger CI. |

### How to create `PRECOMMIT_BOT_TOKEN`
1. Open GitHub: `Settings -> Developer settings -> Personal access tokens -> Fine-grained tokens -> Generate new token`.
2. Set repository access to this repository (`Only select repositories`).
3. Grant repository permissions:
   - `Contents: Read and write`
   - `Issues: Read and write`
   - `Pull requests: Read and write`
4. Copy the generated token.
5. Add it to repository secrets:
   - `Repo -> Settings -> Secrets and variables -> Actions -> New repository secret`
   - Name: `PRECOMMIT_BOT_TOKEN`
   - Value: your generated token
