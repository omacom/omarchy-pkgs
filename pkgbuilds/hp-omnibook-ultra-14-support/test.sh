#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

# package() smoke test & shared Glymur power dependency
pkgdir="$scratch/pkg"
(
  cd "$package_dir"
  # shellcheck source=/dev/null
  source ./PKGBUILD
  package
  printf '%s\n' "${depends[@]}" >"$scratch/depends"
)
grep -qx 'qualcomm-glymur-power' "$scratch/depends" ||
  fail "package() declares dependency on qualcomm-glymur-power"
cmp -s "$pkgdir/usr/share/doc/hp-omnibook-ultra-14-support/README.md" \
  "$package_dir/README.package.md" ||
  fail "package() installs README.md"
cmp -s "$pkgdir/usr/share/licenses/hp-omnibook-ultra-14-support/LICENSE" \
  "$package_dir/LICENSE" ||
  fail "package() installs LICENSE"

echo "ok - HP OmniBook Ultra 14 shared Glymur power dependency and package layout"
