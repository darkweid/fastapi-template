#!/usr/bin/env bash
# Prints `true` when the CI run that triggered CD built an image and no later push
# run of that workflow on the branch built another, `false` when there is nothing to
# deploy. Fails when GitHub's answer does not say.
# Needs RUN_ID, RUN_ATTEMPT, RUN_NUMBER, WORKFLOW_ID, BRANCH and HEAD_SHA of the
# triggering run.
set -euo pipefail

runs="repos/${GITHUB_REPOSITORY}/actions/runs"
# A dispatch without a tag takes the head of the selected ref instead.
dispatch="run this workflow by hand on branch ${BRANCH} with image_tag=sha-${HEAD_SHA:0:12}"

# CI always defines the build job, so an answer without a finished one is an
# incomplete API response, seen right after CI ends: it is asked again.
build_conclusion() {
  local conclusion="" try
  for try in 1 2 3 4 5 6; do
    conclusion="$(gh api --paginate "${runs}/$1/attempts/$2/jobs?per_page=100" \
      --jq '.jobs[] | select(.name | endswith("Build & push image")) | .conclusion // empty')" \
      || conclusion=""
    case "$conclusion" in
      success|skipped) echo "$conclusion"; return ;;
    esac
    [ "$try" -eq 6 ] || sleep 10
  done
  echo "::error::CI run $1 has no finished build job (got '${conclusion:-absent}'). To deploy, ${dispatch}." >&2
  return 1
}

conclusion="$(build_conclusion "$RUN_ID" "$RUN_ATTEMPT")"
if [ "$conclusion" = skipped ]; then
  echo "::notice::CI run ${RUN_ID} skipped the image build; nothing to deploy." >&2
  echo false
  exit 0
fi

# A re-run keeps its run number, so re-running an old CI or CD run is caught here.
later="$(gh api --method GET "repos/${GITHUB_REPOSITORY}/actions/workflows/${WORKFLOW_ID}/runs" \
  -f branch="$BRANCH" -f event=push -f status=success -f per_page=100 \
  --jq ".workflow_runs[] | select(.run_number > ${RUN_NUMBER}) | \"\(.id) \(.run_attempt) \(.head_sha)\"")"
while read -r id attempt sha; do
  [ -n "$id" ] || continue
  conclusion="$(build_conclusion "$id" "$attempt")"
  if [ "$conclusion" = success ]; then
    echo "::notice::Commit ${sha} was built later; this older one is not deployed. To go back to it, ${dispatch}." >&2
    echo false
    exit 0
  fi
done <<< "$later"
echo true
