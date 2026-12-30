#!/usr/bin/env bash
# Prints the commit a push is compared with to decide whether it is documentation
# only: the head of the latest successful push run of the calling workflow on this
# branch. The commit before the push is not enough, because the run that had to
# build its code may have been cancelled or have failed. Prints nothing when there
# is no such commit, and the caller then runs everything. Needs the full history.
set -euo pipefail

none() {
  echo "::notice::$1; the whole pipeline runs." >&2
  exit 0
}

# <owner>/<repo>/.github/workflows/<file>@<ref>; in a called workflow it names the caller.
workflow="${GITHUB_WORKFLOW_REF%%@*}"
workflow="${workflow##*/}"

base="$(gh api --method GET "repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/runs" \
  -f branch="$GITHUB_REF_NAME" -f event=push -f status=success -f per_page=1 \
  --jq '.workflow_runs[0].head_sha // empty')" || none "The last successful run could not be read"
[ -n "$base" ] || none "No successful run on this branch yet"
git merge-base --is-ancestor "$base" "$GITHUB_SHA" 2>/dev/null \
  || none "The last successful run is not on this commit's history"
echo "$base"
