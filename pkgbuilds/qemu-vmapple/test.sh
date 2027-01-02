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
pins=$(bash -c 'source "$1" >/dev/null 2>&1; printf "%s\n" "${_omvm_pins[@]}"; echo "now $pkgver-$pkgrel $_omvm_commit"' _ "$recipe")
last=$(grep -v '^now ' <<<"$pins" | tail -1)
now=$(grep '^now ' <<<"$pins")
[[ "now $last" == "$now" ]] ||
  fail "qemu-vmapple records its version for its omvm pin (bump pkgrel with _omvm_commit, then add the pair)" "last: $last; recipe: ${now#now }"
pass "qemu-vmapple records its version for its omvm pin"
versions=$(grep -v '^now ' <<<"$pins" | cut -d' ' -f1)
commits=$(grep -v '^now ' <<<"$pins" | cut -d' ' -f2)
[[ -z $(sort <<<"$versions" | uniq -d) && -z $(sort <<<"$commits" | uniq -d) ]] ||
  fail "qemu-vmapple gives every omvm pin its own version" "$pins"
pass "qemu-vmapple gives every omvm pin its own version"
