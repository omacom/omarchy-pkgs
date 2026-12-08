#!/bin/bash
set -euo pipefail

# The kernels' evdi modules and libevdi stay on one release, so the
# library never speaks an ioctl ABI the module lacks.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
KERNELS=(linux-omarchy:x86_64 linux-omarchy-eevdf:x86_64 linux-omarchy-muqss:x86_64)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Sourcing reads the recipes' variables without running any of their functions.
recipe() {
  (CARCH=${3:-x86_64}; source "$1/PKGBUILD"; eval "$2")
}

version=$(recipe "$PKGBUILDS/evdi" 'echo "$pkgver"')

for entry in "${KERNELS[@]}"; do
  kernel=${entry%:*}
  found=$(recipe "$PKGBUILDS/$kernel" 'echo "$_evdiver"' "${entry#*:}")
  [[ $found == "$version" ]] || fail "$kernel builds evdi ${found:-nothing}, evdi is $version"
done

echo "evdi $version in step between evdi and ${#KERNELS[@]} kernels"
