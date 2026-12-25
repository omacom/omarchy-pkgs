#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
repo_root=$(realpath "$package_dir/../..")
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

# The iwlwifi poll patch, applied as prepare() does to the stock helper, stops
# at the first failed NIC access in every x86_64 kernel that carries it.
poll_patch=0663-iwlwifi-abort-prph-poll-on-nic-access-failure.patch
helper=drivers/net/wireless/intel/iwlwifi/iwl-io.c

stock_helper() {
  mkdir -p "$1/${helper%/*}"
  cp "$repo_root/tests/fixtures/iwlwifi/iwl-io.c" "$1/$helper"
}

stock_helper "$scratch/stock"
if python3 "$repo_root/tests/iwlwifi-prph-poll.py" "$scratch/stock/$helper" >"$scratch/stock.log" 2>&1; then
  fail "the poll cases pass without the patch, so they prove nothing"
fi
grep -q 'attempts == 1 && reads == 0' "$scratch/stock.log" ||
  fail "the stock helper failed for another reason: $(<"$scratch/stock.log")"

for kernel in linux-omarchy linux-omarchy-eevdf linux-omarchy-muqss; do
  stock_helper "$scratch/$kernel"
  patch -d "$scratch/$kernel" -Np1 --fuzz=0 <"$repo_root/pkgbuilds/$kernel/$poll_patch" >/dev/null ||
    fail "$kernel: $poll_patch does not apply"
  python3 "$repo_root/tests/iwlwifi-prph-poll.py" "$scratch/$kernel/$helper" ||
    fail "$kernel: the patched poll helper misbehaves"
done
