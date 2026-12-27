#!/bin/bash
set -euo pipefail

# The kernels' OpenRazer modules and openrazer-driver's udev rules stay on one
# release, so the rules never name a device the modules do not drive.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
KERNELS=(linux-omarchy-modules linux-omarchy-eevdf-modules linux-omarchy-muqss-modules)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Sourcing reads the recipes' variables without running any of their functions.
recipe() {
  (CARCH=x86_64; source "$1/PKGBUILD"; eval "$2")
}

version=$(recipe "$PKGBUILDS/openrazer-driver" 'echo "$pkgver"')
commit=$(recipe "$PKGBUILDS/openrazer-driver" 'echo "${_openrazer_commit:-}"')

for kernel in "${KERNELS[@]}"; do
  found=$(recipe "$PKGBUILDS/$kernel" 'echo "$_openrazerver"')
  [[ $found == "$version" ]] || fail "$kernel builds OpenRazer ${found:-nothing}, openrazer-driver is $version"
  found_commit=$(recipe "$PKGBUILDS/$kernel" 'echo "${_openrazer_commit:-}"')
  [[ $found_commit == "$commit" ]] || fail "$kernel pins OpenRazer commit ${found_commit:-none}, openrazer-driver pins ${commit:-none}"
done

echo "OpenRazer $version${commit:+ ($commit)} in step between openrazer-driver and ${#KERNELS[@]} kernels"
