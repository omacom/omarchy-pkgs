#!/bin/bash
set -euo pipefail

# The x86_64 modules recipes build one evdi release, so every Omarchy kernel
# loads the same module whichever of them is booted.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
RECIPES=(linux-omarchy-modules linux-omarchy-eevdf-modules linux-omarchy-muqss-modules)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Sourcing reads the recipes' variables without running any of their functions.
recipe() {
  (CARCH=x86_64; source "$1/PKGBUILD"; eval "$2")
}

version=$(recipe "$PKGBUILDS/${RECIPES[0]}" 'echo "$_evdiver"')
[[ -n $version ]] || fail "${RECIPES[0]} builds no evdi"

for name in "${RECIPES[@]:1}"; do
  found=$(recipe "$PKGBUILDS/$name" 'echo "$_evdiver"')
  [[ $found == "$version" ]] || fail "$name builds evdi ${found:-nothing}, ${RECIPES[0]} builds $version"
done

echo "evdi $version in step across ${#RECIPES[@]} modules recipes"
