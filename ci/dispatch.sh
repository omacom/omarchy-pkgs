#!/bin/bash
# Start one of the repo's scheduled workflows with workflow_dispatch.
#
# GitHub's own `on: schedule` runs this repo's crons 3 to 7 hours late and
# fires an hourly cron about one slot in four. A dispatch starts in seconds,
# so the controller box keeps the clock: one systemd timer per schedule in
# controller-box/, each running `dispatch.sh <name>`.
#
# Environment:
#   GITHUB_TOKEN   fine-grained PAT: Actions read and write
#   REPO           owner/name
set -euo pipefail

REPO=${REPO:?owner/name}
: "${GITHUB_TOKEN:?}"
if [[ $GITHUB_TOKEN == *[$'\r\n"\\']* ]]; then
  echo "GITHUB_TOKEN contains unsupported characters" >&2
  exit 1
fi
REF=${REF:-master}

case "${1:-}" in
  sync-five-minute) workflow=sync-upstream.yml inputs='{"cadence":"five-minute"}' ;;
  sync-hourly)     workflow=sync-upstream.yml  inputs='{"cadence":"hourly"}' ;;
  sync-six-hourly) workflow=sync-upstream.yml  inputs='{"cadence":"six-hourly"}' ;;
  sync-rebuilds)   workflow=sync-rebuilds.yml  inputs='{}' ;;
  builder-images)  workflow=builder-images.yml inputs='{}' ;;
  *) echo "usage: $0 sync-five-minute|sync-hourly|sync-six-hourly|sync-rebuilds|builder-images" >&2; exit 2 ;;
esac

echo "dispatching $workflow on $REF with $inputs"
jq -nc --arg ref "$REF" --argjson inputs "$inputs" '{ref: $ref, inputs: $inputs}' |
  curl -sS --fail-with-body --connect-timeout 10 --max-time 30 \
    --config /dev/fd/3 \
    -X POST -H "Accept: application/vnd.github+json" --data @- \
    "https://api.github.com/repos/$REPO/actions/workflows/$workflow/dispatches" \
    3<<<"header = \"Authorization: Bearer $GITHUB_TOKEN\""
