#!/usr/bin/env bash
#
# open-pr.sh — publish the current branch as a pull request against master.
#
# Merges the latest origin/master into the branch, runs scripts/qa.sh, pushes
# the branch, creates the pull request with `gh pr create` unless the branch
# already has one, then waits until CI registers the checks and watches them.
# `gh pr checks --watch` alone exits with "no checks reported" when it runs
# before GitHub registers the checks (https://github.com/cli/cli/issues/7401).
#
# Usage:
#   scripts/open-pr.sh [gh pr create options]   e.g. --title "..." --body "..."
#   scripts/open-pr.sh --help                   Show this help.
#
# Re-run it after resolving merge conflicts, or to push new commits to a branch
# that has a pull request: it then sets the title and body it is given with
# `gh pr edit`. Exits non-zero when the merge, the QA gate, the push or a CI
# check fails; for a failed check it prints the command that shows the log of
# each failed job.

set -euo pipefail

cd "$(dirname "$0")/.."

case "${1:-}" in
  -h | --help)
    sed -n '3,18p' "$0" | sed 's/^# \{0,1\}//'
    exit 0
    ;;
esac

branch=$(git symbolic-ref --short HEAD)
if [[ "$branch" == "master" ]]; then
  echo "open-pr.sh: on master; create a feature branch first." >&2
  exit 1
fi
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "open-pr.sh: uncommitted changes; commit or stash them first." >&2
  exit 1
fi

git fetch origin
if ! git merge --no-edit origin/master; then
  echo "open-pr.sh: merging origin/master failed; resolve the conflicts," \
    "commit, and re-run." >&2
  exit 1
fi

scripts/qa.sh

git push -u origin HEAD

if gh pr view --json number >/dev/null 2>&1; then
  # The title and body options of `gh pr create` that `gh pr edit` takes too.
  edit=()
  while (($#)); do
    case "$1" in
      -t | --title | -b | --body | -F | --body-file) edit+=("$1" "$2"); shift 2 ;;
      --title=* | --body=* | --body-file=*) edit+=("$1"); shift ;;
      *) shift ;;
    esac
  done
  if ((${#edit[@]})); then
    gh pr edit "${edit[@]}"
  fi
else
  gh pr create --base master "$@"
fi
pr=$(gh pr view --json number --jq .number)

# Wait up to 5 minutes for CI to register the checks of the pushed commit.
for _ in $(seq 30); do
  if [[ $(gh pr view "$pr" --json statusCheckRollup --jq '.statusCheckRollup | length') -gt 0 ]]
  then
    break
  fi
  sleep 10
done

status=0
gh pr checks "$pr" --watch --interval 20 || status=$?
if ((status)); then
  echo "open-pr.sh: a CI check failed; find its cause in the log of the failed job:" >&2
  gh pr checks "$pr" --json bucket,link --jq \
    '.[] | select(.bucket == "fail") | .link | capture("/job/(?<id>[0-9]+)")
      | "  gh run view --log-failed --job \(.id)"' >&2
  echo "A check that passes on a re-run failed for a cause too, such as a race" \
    "or a query plan (2f9d186)." >&2
  exit "$status"
fi
