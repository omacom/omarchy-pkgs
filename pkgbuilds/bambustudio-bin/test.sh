#!/bin/bash
set -euo pipefail

source "$(dirname -- "${BASH_SOURCE[0]}")/bambustudio-bin.install"

# Exercise the real upgrade hook without touching the package database or /opt.
root=/opt/bambustudio-bin/resources
function /usr/bin/pacman() {
  printf '%s/\n' "$root/calib" "$root/fonts"
}

find() {
  printf '%s\0' "$root/calib" "$root/local files" "$root/fonts"
  return "$scan_status"
}

chmod() {
  attempted+=("$3")
  [[ $3 != "$blocked" ]]
}

scan_status=0
blocked=$root/calib
attempted=()
if post_upgrade; then
  echo "The hook ignored a failed permission change" >&2
  exit 1
fi
[[ ${attempted[*]} == "$root/calib $root/fonts" ]] || {
  echo "Expected both packaged directories and no local additions, got ${attempted[*]}" >&2
  exit 1
}

blocked=""
scan_status=1
if post_upgrade; then
  echo "The hook ignored an incomplete directory scan" >&2
  exit 1
fi

scan_status=0
post_upgrade
