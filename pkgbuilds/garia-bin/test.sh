#!/bin/bash

set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)

fail() {
  echo "not ok - $1" >&2
  exit 1
}

source "$package_dir/PKGBUILD"

[[ $pkgname == garia-bin ]] || fail "package name is garia-bin"
[[ " ${arch[*]} " == *" x86_64 "* ]] || fail "package is built for x86_64"
[[ " ${provides[*]} " == *" garia "* ]] || fail "package provides garia"
[[ " ${conflicts[*]} " == *" garia "* ]] || fail "package conflicts with garia"
(( ${#source[@]} == ${#sha256sums[@]} )) || fail "every source has a checksum"

for dep in cairo dbus gcc-libs gdk-pixbuf2 glib2 gtk3 libayatana-appindicator libsoup3 openssl webkit2gtk-4.1 zlib; do
  [[ " ${depends[*]} " == *" $dep "* ]] || fail "missing direct runtime dependency: $dep"
done

grep -q 'usr/lib/Garia' "$package_dir/PKGBUILD" ||
  fail "Garia resources are installed under usr/lib/Garia"
grep -q 'usr/bin/aria2c' "$package_dir/PKGBUILD" ||
  fail "bundled aria2 sidecar is packaged"
grep -q 'usr/bin/ffmpeg' "$package_dir/PKGBUILD" ||
  fail "bundled ffmpeg sidecar is packaged"
