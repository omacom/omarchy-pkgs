#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}

[[ -f $package_dir/PKGBUILD ]] || fail "the package has a PKGBUILD"
source "$package_dir/PKGBUILD"
[[ " ${arch[*]} " == " x86_64 " ]] || fail "the package is x86_64 only"
[[ -z ${groups+set} ]] || (( ${#groups[@]} == 0 )) || fail "the package belongs to no platform group"

# makepkg runs package() in $srcdir; stand in a built topology so the unit
# test need not fetch SOF. build() itself checks the topology's sha256.
srcdir="$scratch/src"
mkdir -p "$srcdir"
for f in "${source[@]}"; do
  [[ $f == *::* ]] && continue
  cp -r "$package_dir/$f" "$srcdir/"
done
printf 'stub\n' >"$srcdir/huawei-vghh-quad.tplg"

pkgdir="$scratch/pkg"
(cd "$srcdir" && package)

topology="$pkgdir/usr/lib/firmware/intel/sof-ipc4-tplg/huawei-vghh-quad.tplg"
[[ -f $topology && ! -L $topology ]] || fail "the four-channel topology is installed"

modprobe="$pkgdir/usr/lib/modprobe.d/huawei-vghh-audio.conf"
[[ -f $modprobe ]] || fail "the modprobe option is installed"
grep -vE '^[[:space:]]*(#|$)' "$modprobe" | grep -qxF 'options snd_sof tplg_filename=huawei-vghh-quad.tplg' ||
  fail "the modprobe option selects the shipped topology"
(( $(grep -cvE '^[[:space:]]*(#|$)' "$modprobe") == 1 )) || fail "the modprobe file sets nothing else"

echo "ok - huawei-vghh-audio"
