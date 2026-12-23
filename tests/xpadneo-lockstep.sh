#!/bin/bash
set -euo pipefail

# The kernels' xpadneo modules and xpadneo's udev rules stay on one
# release, so the rules never rebind a device the module does not drive.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
KERNELS=(linux-omarchy-modules:x86_64 linux-omarchy-eevdf-modules:x86_64 linux-omarchy-muqss-modules:x86_64 linux-omarchy-aarch64-modules:aarch64)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Sourcing reads the recipes' variables without running any of their functions.
recipe() {
  (CARCH=${3:-x86_64}; source "$1/PKGBUILD"; eval "$2")
}

version=$(recipe "$PKGBUILDS/xpadneo" 'echo "$pkgver"')

for entry in "${KERNELS[@]}"; do
  kernel=${entry%:*}
  found=$(recipe "$PKGBUILDS/$kernel" 'echo "$_xpadneover"' "${entry#*:}")
  [[ $found == "$version" ]] || fail "$kernel builds xpadneo ${found:-nothing}, xpadneo is $version"
done

echo "xpadneo $version in step between xpadneo and ${#KERNELS[@]} kernels"
