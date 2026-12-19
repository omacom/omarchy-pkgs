#!/bin/bash
set -euo pipefail

package_dir=$(realpath "${BASH_SOURCE[0]%/*}")
recipe=$package_dir/PKGBUILD
metadata=$package_dir/.omarchy/package.json

fail() {
  echo "not ok - $1" >&2
  [[ $# -lt 2 ]] || printf '%s\n' "$2" >&2
  exit 1
}
pass() {
  echo "ok - $1"
}

bash -n "$recipe" || fail "the recipe parses"
fields=$(bash -c 'source "$1" >/dev/null 2>&1; echo "$pkgver $_commit"; printf "%s\n" "${depends[@]}"' _ "$recipe")
read -r pkgver commit <<<"${fields%%$'\n'*}"
depends=$(tail -n +2 <<<"$fields")

[[ $pkgver =~ ^0\.1\.0\.r[0-9]+\.g${commit:0:7}$ ]] || fail "omvm-uid1-provider's pkgver names its pinned omvm commit" "pkgver=$pkgver _commit=$commit"
pass "omvm-uid1-provider's pkgver names its pinned omvm commit"

grep -qx "depends=('linux-aurora=[^'\$]*')" "$recipe" || fail "omvm-uid1-provider depends on one literal linux-aurora version" "$depends"
kernel=${depends#linux-aurora=}
[[ $depends != *$'\n'* && $depends == linux-aurora=* && $kernel == *-* ]] ||
  fail "omvm-uid1-provider depends on one exact linux-aurora pkgver-pkgrel" "$depends"
pass "omvm-uid1-provider depends on one exact linux-aurora pkgver-pkgrel"

recorded=$(jq -r '.rebuilt_against.aarch64["linux-aurora"] // empty' "$metadata")
jq -e '.rebuild_on == ["linux-aurora"]' "$metadata" >/dev/null || fail "omvm-uid1-provider is rebuilt when linux-aurora moves"
[[ $recorded == "$kernel" ]] || fail "omvm-uid1-provider records the linux-aurora it depends on" "rebuilt_against: $recorded; depends: $kernel"
pass "omvm-uid1-provider is rebuilt when linux-aurora moves"

grep -Fq '"$pkgdir/usr/lib/omvm-apple-services/omvm-uid1-provider.ko"' "$recipe" ||
  fail "omvm-uid1-provider installs the module where omvm's pacman hook watches"
pass "omvm-uid1-provider installs the module where omvm's pacman hook watches"
