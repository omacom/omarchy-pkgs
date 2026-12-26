#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

source "$package_dir/PKGBUILD"
[[ " ${arch[*]} " == " aarch64 " && " ${groups[*]} " == *" omarchy-platform-qualcomm "* ]] ||
  fail "the package is tagged Qualcomm-only for aarch64"

srcdir="$scratch/src"
pkgdir="$scratch/pkg"
mkdir -p "$srcdir"
cp "$package_dir/README.package.md" "$srcdir/"

if [[ -f "${_crd_tplg}.zst" || -f "$_crd_tplg" ]]; then
  (cd "$srcdir" && build)
else
  printf 'stub-topology' >"$srcdir/GLYMUR-LENOVO-Yoga-Slim7x-tplg.bin"
fi

(cd "$srcdir" && package)

tplg="$pkgdir/usr/lib/firmware/qcom/glymur/GLYMUR-LENOVO-Yoga-Slim7x-tplg.bin.xz"
[[ -s $tplg ]] || fail "installs compressed GLYMUR-LENOVO-Yoga-Slim7x-tplg.bin.xz"
[[ -z $(find "$pkgdir/usr/lib/firmware" -type f ! -name '*.xz') ]] ||
  fail "installs no uncompressed firmware path linux-firmware-qcom could also ship"
[[ -s "$pkgdir/usr/share/doc/$pkgname/README.md" ]] || fail "installs package README"

echo "ok - lenovo-yoga-slim-7-14q8y11-audio"
