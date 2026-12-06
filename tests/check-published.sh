#!/bin/bash
# Self-test for bin/check-published against local channel databases.
# Needs pacman, vercmp, git and curl (run in the Arch test container).
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT

pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; cat "$T/out"; exit 1; }

make_db() { # make_db <arch> "name version"...
  local arch=$1 stage="$T/stage-$1" entry name ver
  shift
  rm -rf "$stage"; mkdir -p "$stage" "$T/repo/edge/$arch"
  for entry in "$@"; do
    name=${entry%% *}; ver=${entry#* }
    mkdir -p "$stage/$name-$ver"
    printf '%%FILENAME%%\n%s-%s-any.pkg.tar.zst\n\n%%NAME%%\n%s\n\n%%VERSION%%\n%s\n\n' "$name" "$ver" "$name" "$ver" >"$stage/$name-$ver/desc"
  done
  (cd "$stage" && tar -czf "$T/repo/edge/$arch/omarchy.db" -- *)
}
recipe() { # recipe <dir> <pkgver> <pkgrel> <arches>
  mkdir -p "$T/pkgbuilds/$1"
  printf 'pkgname=(%s)\npkgver=%s\npkgrel=%s\narch=(%s)\n' "$1" "$2" "$3" "$4" >"$T/pkgbuilds/$1/PKGBUILD"
}
check() { OMARCHY_PKGBUILDS="$T/pkgbuilds" OMARCHY_REPO_URL="file://$T/repo" "$ROOT/bin/check-published" "$@" >"$T/out" 2>&1; }

recipe both 1.0 2 'x86_64 aarch64'
recipe x86only 1.0 1 x86_64
recipe older 1.0 1 any
make_db x86_64 "both 1.0-2" "x86only 1.0-1" "older 1.0-3"
make_db aarch64 "both 1.0-2" "older 1.0-3"
check --grace-hours 0 && grep -q 'edge serves every recipe' "$T/out" \
  && pass "edge at or ahead of every recipe, and a recipe not built for an arch, pass" || fail "clean tree"

recipe both 1.0 3 'x86_64 aarch64'
status=0; check --grace-hours 0 || status=$?
(( status == 1 )) && grep -q '\[aarch64\] edge serves both 1.0-2, but pkgbuilds/both builds 1.0-3' "$T/out" \
  && grep -q '\[x86_64\] edge serves both 1.0-2' "$T/out" \
  && pass "a recipe edge never published is a finding on each arch" || fail "unpublished recipe not found"

recipe both 1.0 2 'x86_64 aarch64'
recipe fresh 1.0 1 any
status=0; check --grace-hours 0 || status=$?
(( status == 1 )) && grep -q 'edge serves fresh nothing, but pkgbuilds/fresh builds 1.0-1' "$T/out" \
  && pass "a recipe edge has never served is a finding" || fail "missing recipe not found"

git -C "$T/pkgbuilds" init -q
git -C "$T/pkgbuilds" add -A
git -C "$T/pkgbuilds" -c user.name=t -c user.email=t@t commit -qm fixture
check && pass "a recipe changed within the grace period is left to its publish" || fail "grace period"

rm "$T/repo/edge/aarch64/omarchy.db"
status=0; check --grace-hours 0 || status=$?
(( status == 1 )) && grep -q 'could not fetch' "$T/out" \
  && pass "a finding still fails when the other arch cannot be read" || fail "finding lost to an outage"
rm -rf "$T/pkgbuilds/fresh"
status=0; check --grace-hours 0 || status=$?
(( status == 2 )) && pass "an unreadable channel exits 2, not as a finding" || fail "outage exit $status"
