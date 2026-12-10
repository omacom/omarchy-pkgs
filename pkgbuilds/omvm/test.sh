#!/bin/bash
set -euo pipefail

package_dir=$(realpath "${BASH_SOURCE[0]%/*}")
recipe=$package_dir/PKGBUILD

fail() {
  echo "not ok - $1" >&2
  [[ $# -lt 2 ]] || printf '%s\n' "$2" >&2
  exit 1
}
pass() {
  echo "ok - $1"
}

bash -n "$recipe" || fail "the recipe parses"
read -r epoch pkgver commit < <(bash -c 'source "$1" >/dev/null 2>&1; echo "${epoch:-0} $pkgver $_commit"' _ "$recipe")
[[ $epoch == 1 ]] || fail "omvm keeps epoch 1" "epoch=$epoch"
pass "omvm keeps epoch 1"
[[ $pkgver =~ ^0\.1\.0\.r[0-9]+\.g${commit:0:7}$ ]] || fail "omvm's pkgver names its pinned commit" "pkgver=$pkgver _commit=$commit"
pass "omvm's pkgver names its pinned commit"
grep -Fq 'install -Dm644 packaging/pacman/omvm-apple-helpers.hook "$pkgdir/usr/share/libalpm/hooks/omvm-apple-helpers.hook"' "$recipe" ||
  fail "omvm installs its Apple helpers pacman hook"
pass "omvm installs its Apple helpers pacman hook"
