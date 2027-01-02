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

for dep in cairo dbus ffmpeg gdk-pixbuf2 glib2 gtk3 hicolor-icon-theme libayatana-appindicator \
  libcrypto.so=3-64 libgcc libsoup3 libssl.so=3-64 libstdc++ webkit2gtk-4.1 yt-dlp zlib; do
  [[ " ${depends[*]} " == *" $dep "* ]] || fail "missing direct runtime dependency: $dep"
done

grep -q 'usr/lib/Garia' "$package_dir/PKGBUILD" ||
  fail "Garia resources are installed under usr/lib/Garia"
grep -q 'usr/bin/aria2c' "$package_dir/PKGBUILD" ||
  fail "bundled aria2 sidecar is packaged"
! grep -q 'usr/bin/ffmpeg' "$package_dir/PKGBUILD" ||
  fail "ffmpeg comes from the system package"
grep -q '! -path ./resources/yt-dlp' "$package_dir/PKGBUILD" ||
  fail "yt-dlp comes from the system package"
grep -q 'aria2-COPYING' "$package_dir/PKGBUILD" ||
  fail "aria2 license is installed"
