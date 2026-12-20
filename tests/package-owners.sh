#!/bin/bash
# Self-test for helpers/package-owners.sh against packages that makepkg
# builds under fakeroot. Needs makepkg and bsdtar (run in the Arch test
# container).
# shellcheck disable=SC2016 # package() bodies are expanded by makepkg, not here
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
source "$ROOT/helpers/package-owners.sh"
T=$(mktemp -d); chmod 755 "$T"; trap 'rm -rf "$T"' EXIT

# A vendor tarball made by a CI runner records its files as uid 1001, as
# Bitwarden's arm64 release does.
mkdir -p "$T/vendor/app"
echo app > "$T/vendor/app/app"
bsdtar -czf "$T/vendor.tar.gz" --uid 1001 --gid 1001 -C "$T/vendor" app

mkpkg() { # mkpkg <name> <package() body> [arch]
  local d="$T/src/$1" arch="${3:-any}"
  mkdir -p "$d"
  cp "$T/vendor.tar.gz" "$d/"
  printf 'pkgname=%s\npkgver=1\npkgrel=1\narch=(%s)\noptions=(!debug !strip)\nsource=(vendor.tar.gz)\nnoextract=(vendor.tar.gz)\nsha256sums=(SKIP)\npackage() {\n%s\n}\n' "$1" "$arch" "$2" > "$d/PKGBUILD"
  if (( EUID == 0 )); then
    id -u fixture >/dev/null 2>&1 || useradd -m fixture
    chmod 755 "$T/src"
    chown -R fixture "$d"
    (cd "$d" && runuser -u fixture -- env PKGEXT=.pkg.tar.zst makepkg -f --nodeps >/dev/null 2>&1)
  else
    (cd "$d" && PKGEXT=.pkg.tar.zst makepkg -f --nodeps >/dev/null 2>&1)
  fi
  echo "$d/$1-1-1-$arch.pkg.tar.zst"
}
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; cat "$T/out"; exit 1; }

if (( EUID == 0 )); then
  id -u fixture >/dev/null 2>&1 || useradd -m fixture
  mkdir -p "$T/src"; chmod 755 "$T/src"
fi
mkpkg runner 'install -d "$pkgdir/opt/app"; bsdtar -xf vendor.tar.gz -C "$pkgdir/opt/app"' >"$T/p-runner" & p1=$!
mkpkg root 'install -d "$pkgdir/opt/app"; bsdtar --no-same-owner -xf vendor.tar.gz -C "$pkgdir/opt/app"' >"$T/p-root" & p2=$!
mkpkg games 'install -Dm644 /dev/null "$pkgdir/var/games/app/scores"; chgrp 50 "$pkgdir/var/games/app/scores"' >"$T/p-games" & p3=$!
mkpkg users 'install -Dm644 /dev/null "$pkgdir/usr/share/app/data"; chgrp 100 "$pkgdir/usr/share/app/data"' >"$T/p-users" & p4=$!
mkpkg badmodes 'install -Dm664 /dev/null "$pkgdir/etc/tmpfiles.d/omarchy.conf"; install -dm777 "$pkgdir/usr/share/app/open"; install -Dm1666 /dev/null "$pkgdir/usr/share/app/sticky-file"' >"$T/p-badmodes" & p5=$!
mkpkg okmodes 'install -dm1777 "$pkgdir/var/tmp/sticky"; install -dm750 "$pkgdir/etc/sudoers.d"; install -Dm440 /dev/null "$pkgdir/etc/sudoers.d/omarchy"; ln -s /etc/sudoers.d/omarchy "$pkgdir/var/tmp/link"' >"$T/p-okmodes" & p6=$!
mkpkg anyelf 'install -Dm755 /bin/true "$pkgdir/usr/share/app/my helper"; install -Dm000 /bin/true "$pkgdir/etc/skel/hidden"' >"$T/p-anyelf" & p7=$!
mkpkg anyfw 'install -Dm644 /bin/true "$pkgdir/usr/lib/firmware/qcom/dsp.mbn"; ln -s /nonexistent "$pkgdir/usr/lib/dangling"' >"$T/p-anyfw" & p8=$!
mkpkg archelf 'install -Dm755 /bin/true "$pkgdir/usr/bin/helper"' "$(uname -m)" >"$T/p-archelf" & p9=$!
for p in "$p1" "$p2" "$p3" "$p4" "$p5" "$p6" "$p7" "$p8" "$p9"; do wait "$p"; done
runner=$(<"$T/p-runner")
root=$(<"$T/p-root")
games=$(<"$T/p-games")
users=$(<"$T/p-users")
badmodes=$(<"$T/p-badmodes")
okmodes=$(<"$T/p-okmodes")
anyelf=$(<"$T/p-anyelf")
anyfw=$(<"$T/p-anyfw")
archelf=$(<"$T/p-archelf")

if check_package_owners "$runner" >"$T/out"; then
  fail "a vendor tarball extracted under fakeroot keeps uid 1001"
fi
grep -q ' 1001 *1001 .* opt/app/app/app$' "$T/out" || fail "the refusal does not name the file and its owner"
pass "refuses the runner's uid from a vendor tarball"

check_package_owners "$root" >"$T/out" || fail "--no-same-owner extraction is refused"
pass "accepts the same tarball extracted with --no-same-owner"

check_package_owners "$games" >"$T/out" || fail "a file in group games is refused"
pass "accepts a system group with a fixed ID"
if check_package_owners "$users" >"$T/out"; then
  fail "a file in group users (100) is accepted"
fi
pass "refuses group users"

if check_package_owners "$root" "$runner" >"$T/out"; then
  fail "a refused file is hidden by an accepted one before it"
fi
pass "refuses when any of several files breaks the rule"

if check_package_owners "$T/missing.pkg.tar.zst" >"$T/out" 2>&1; then
  fail "a file that cannot be read is accepted"
fi
pass "refuses a file it cannot read"

if check_package_owners "$badmodes" >"$T/out"; then
  fail "group/world-writable paths were accepted"
fi
grep -q 'etc/tmpfiles.d/omarchy.conf$' "$T/out" || fail "0664 file missing from refusal"
grep -q 'usr/share/app/open/$' "$T/out" || fail "0777 non-sticky dir missing from refusal"
grep -q 'usr/share/app/sticky-file$' "$T/out" || fail "1666 sticky file missing from refusal"
pass "refuses group/world-writable files, non-sticky 777 dirs, and sticky non-dirs"

check_package_owners "$okmodes" >"$T/out" || fail "1777 sticky dir, 440/750 sudoers, or symlink was refused"
pass "accepts 1777 sticky dirs, 440/750 sudoers, and symlinks"

# Run as unprivileged fixture when root so mode-000 ELF files exercise the
# real builder permission path (root's CAP_DAC_OVERRIDE bypasses mode 000).
if (( EUID == 0 )); then
  if runuser -u fixture -- bash -c 'source "$1" && check_any_package_elfs "$2"' _ "$ROOT/helpers/package-owners.sh" "$anyelf" >"$T/out" 2>&1; then
    fail "arch=('any') package with ELF files was accepted"
  fi
elif check_any_package_elfs "$anyelf" >"$T/out" 2>&1; then
  fail "arch=('any') package with ELF files was accepted"
fi
grep -Fq 'usr/share/app/my helper' "$T/out" || fail "ELF path with space missing from refusal"
grep -Fq 'etc/skel/hidden' "$T/out" || fail "mode-000 ELF missing from refusal"
pass "refuses ELF binaries in arch=('any') packages"

check_any_package_elfs "$root" "$anyfw" "$archelf" >"$T/out" 2>&1 || fail "data-only any, firmware ELF, or arch-specific ELF was refused"
pass "accepts data-only any, usr/lib/firmware ELF, and arch-specific ELF packages"

if check_any_package_elfs "$root" "$anyelf" >"$T/out" 2>&1; then
  fail "refused any package was hidden by an accepted one before it"
fi
grep -Fq "anyelf-1-1-any.pkg.tar.zst is arch=('any') but contains 2 ELF file(s):" "$T/out" || fail "multi-package refusal missing ELF report"
pass "refuses when any of several packages ships an ELF in arch=('any')"

if check_any_package_elfs "$T/missing-1-1-any.pkg.tar.zst" >"$T/out" 2>&1; then
  fail "unreadable any package was accepted"
fi
grep -Fq 'Cannot extract missing-1-1-any.pkg.tar.zst' "$T/out" || fail "missing-archive refusal missing Cannot extract reason"
pass "refuses an unreadable arch=('any') package"
