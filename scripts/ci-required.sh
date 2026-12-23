#!/usr/bin/env bash
# Fail unless every other job of this CI run succeeded. A job that never gets a runner ends as cancelled, but
# `needs.*.result` does not report it, so this reads the jobs themselves.
set -euo pipefail

jobs="$(gh api --paginate \
  "repos/$GITHUB_REPOSITORY/actions/runs/$GITHUB_RUN_ID/attempts/$GITHUB_RUN_ATTEMPT/jobs?per_page=100" \
  --jq '.jobs[] | select(.name != "Required" and .name != "Tag release") | "\(.conclusion)\t\(.name)"')"

if [[ -z "$jobs" ]]; then
  echo "error: found no jobs in this run" >&2
  exit 1
fi

if failed="$(grep -v $'^success\t' <<<"$jobs")"; then
  echo "error: these jobs did not succeed:" >&2
  echo "$failed" >&2
  exit 1
fi

echo "all $(wc -l <<<"$jobs" | tr -d ' ') jobs succeeded"
