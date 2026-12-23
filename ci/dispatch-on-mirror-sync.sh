#!/bin/bash
# Dispatch sync-rebuilds as soon as an edge mirror publishes a new sync.
#
# mirror.omarchy.org (x86_64) and arm-mirror.omarchy.org (aarch64) follow Arch
# and Arch Linux ARM, so edge machines get new libraries or sonames as soon as
# either mirror updates. Each mirror stamps /lastsync when an upload finishes;
# a strictly newer stamp on either mirror starts sync-rebuilds once, which bumps
# what moved and does nothing otherwise. The hourly timer stays as a backstop.
#
# Set MIRROR to poll a single explicit mirror URL (writing mirror-lastsync).
# Otherwise both https://mirror.omarchy.org (mirror-lastsync) and
# ${ARM_MIRROR:-https://arm-mirror.omarchy.org} (arm-mirror-lastsync) are polled
# concurrently so worst-case wall time stays well within TimeoutStartSec=90.
#
# Environment: GITHUB_TOKEN and REPO for dispatch.sh, STATE_DIRECTORY from systemd.
set -euo pipefail

MAX_FUTURE_SKEW=86400
state_dir=${STATE_DIRECTORY:?}
state_dir=${state_dir%/}
lock=$state_dir/.mirror-lastsync.lock

fetch_dir=""
staged_tmps=()
cleanup() {
  if [[ -n $fetch_dir ]]; then
    rm -rf -- "$fetch_dir"
  fi
  local tmp
  for tmp in "${staged_tmps[@]}"; do
    if [[ -n $tmp ]]; then
      rm -f -- "$tmp"
    fi
  done
}
trap cleanup EXIT

has_nul_bytes() {
  [[ $(LC_ALL=C tr -dc '\0' <"$1" | wc -c) -ne 0 ]]
}

if [[ -n ${MIRROR:-} ]]; then
  mirror_urls=("$MIRROR")
  state_names=("mirror-lastsync")
else
  mirror_urls=("https://mirror.omarchy.org" "${ARM_MIRROR:-https://arm-mirror.omarchy.org}")
  state_names=("mirror-lastsync" "arm-mirror-lastsync")
fi

now=$(date +%s)
fetch_dir=$(mktemp -d)
fetched_lastsync=()
had_error=0

fetch_lastsync_to_file() {
  local mirror=$1 out_file=$2 body_file=$3 raw_lastsync parsed
  # Write to a temp file rather than stdout so a timed-out partial transfer cannot
  # concatenate with a retry body. Concurrent mirror fetches + 10s flock + 30s
  # dispatch stay well inside omarchy-rebuilds-on-mirror-sync.service's TimeoutStartSec=90.
  if ! curl -fsS --connect-timeout 10 --max-time 15 --retry 2 --retry-delay 1 --retry-max-time 20 \
    -H "Cache-Control: no-cache" \
    --output "$body_file" \
    "${mirror%/}/lastsync?$now"; then
    return 1
  fi
  if has_nul_bytes "$body_file"; then
    echo "dispatch-on-mirror-sync: NUL bytes in lastsync response from $mirror" >&2
    return 1
  fi
  raw_lastsync=$(<"$body_file")

  if [[ ! $raw_lastsync =~ ^[0-9]{1,18}$ ]]; then
    echo "dispatch-on-mirror-sync: unexpected lastsync from $mirror: ${raw_lastsync:0:80}" >&2
    return 1
  fi
  parsed=$((10#$raw_lastsync))
  if (( parsed == 0 || parsed > now + MAX_FUTURE_SKEW )); then
    echo "dispatch-on-mirror-sync: out-of-range lastsync from $mirror: $parsed (now=$now)" >&2
    return 1
  fi
  printf '%s' "$parsed" >"$out_file"
}

if (( ${#mirror_urls[@]} == 1 )); then
  if fetch_lastsync_to_file "${mirror_urls[0]}" "$fetch_dir/val.0" "$fetch_dir/body.0"; then
    fetched_lastsync[0]=$(<"$fetch_dir/val.0")
  else
    fetched_lastsync[0]=""
    had_error=1
  fi
else
  fetch_pids=()
  for i in "${!mirror_urls[@]}"; do
    fetch_lastsync_to_file "${mirror_urls[$i]}" "$fetch_dir/val.$i" "$fetch_dir/body.$i" &
    fetch_pids[i]=$!
  done
  for i in "${!mirror_urls[@]}"; do
    if wait "${fetch_pids[$i]}"; then
      fetched_lastsync[i]=$(<"$fetch_dir/val.$i")
    else
      fetched_lastsync[i]=""
      had_error=1
    fi
  done
fi

if [[ ! -d $state_dir ]]; then
  echo "dispatch-on-mirror-sync: missing state directory $state_dir" >&2
  exit 1
fi
exec 9>"$lock"
flock -w 10 9

advance_states=()
advance_values=()

for i in "${!mirror_urls[@]}"; do
  lastsync=${fetched_lastsync[$i]}
  [[ -n $lastsync ]] || continue
  state="$state_dir/${state_names[$i]}"
  previous=0
  if [[ -e $state || -L $state ]]; then
    if [[ -L $state || ! -f $state || ! -r $state ]]; then
      echo "dispatch-on-mirror-sync: unreadable state file $state" >&2
      had_error=1
      continue
    fi
    if has_nul_bytes "$state"; then
      echo "dispatch-on-mirror-sync: NUL bytes in state file $state" >&2
      had_error=1
      continue
    fi
    raw_previous=$(<"$state")
    if [[ ! $raw_previous =~ ^[0-9]{1,18}$ ]]; then
      echo "dispatch-on-mirror-sync: invalid state in $state: ${raw_previous:0:80}" >&2
      had_error=1
      continue
    fi
    previous=$((10#$raw_previous))
    if (( previous > now + MAX_FUTURE_SKEW )); then
      echo "dispatch-on-mirror-sync: out-of-range state in $state: $previous (now=$now)" >&2
      had_error=1
      continue
    fi
  fi

  if (( lastsync <= previous )); then
    if (( lastsync < previous )); then
      echo "dispatch-on-mirror-sync: ignoring older lastsync $lastsync from ${mirror_urls[$i]} (state is $previous)" >&2
    fi
    continue
  fi

  advance_states+=("$state")
  advance_values+=("$lastsync")
  tmp=$(mktemp "$state_dir/.${state_names[$i]}.tmp.XXXXXX")
  printf "%s\n" "$lastsync" >"$tmp"
  staged_tmps+=("$tmp")
done

if (( ${#advance_states[@]} > 0 )); then
  timeout -k 5 30 "$(dirname "$0")/dispatch.sh" sync-rebuilds
  for i in "${!advance_states[@]}"; do
    mv -f -- "${staged_tmps[$i]}" "${advance_states[$i]}"
    staged_tmps[i]=""
  done
fi

exit "$had_error"
