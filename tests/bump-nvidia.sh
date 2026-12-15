#!/bin/bash
set -euo pipefail

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
BUMP="$REPO_ROOT/bin/bump-nvidia"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

old=620.73.04
new=620.85.02

# Create tiny local mirror files for old and new releases.
mirror="$work/mirror"
for ver in "$old" "$new"; do
  mkdir -p "$mirror/Linux-x86_64/$ver" "$mirror/Linux-aarch64/$ver" "$mirror/NVIDIA-kernel-module-source"
  printf 'x86_64-%s\n' "$ver" > "$mirror/Linux-x86_64/$ver/NVIDIA-Linux-x86_64-$ver.run"
  printf 'aarch64-%s\n' "$ver" > "$mirror/Linux-aarch64/$ver/NVIDIA-Linux-aarch64-$ver.run"
  printf 'open-%s\n' "$ver" > "$mirror/NVIDIA-kernel-module-source/NVIDIA-kernel-module-source-$ver.tar.xz"
done

sum_of() { "$1" "$2" | cut -d' ' -f1; }

old_x86_512=$(sum_of sha512sum "$mirror/Linux-x86_64/$old/NVIDIA-Linux-x86_64-$old.run")
old_arm_512=$(sum_of sha512sum "$mirror/Linux-aarch64/$old/NVIDIA-Linux-aarch64-$old.run")
old_src_512=$(sum_of sha512sum "$mirror/NVIDIA-kernel-module-source/NVIDIA-kernel-module-source-$old.tar.xz")
old_src_256=$(sum_of sha256sum "$mirror/NVIDIA-kernel-module-source/NVIDIA-kernel-module-source-$old.tar.xz")
old_src_b2=$(sum_of b2sum "$mirror/NVIDIA-kernel-module-source/NVIDIA-kernel-module-source-$old.tar.xz")

new_x86_512=$(sum_of sha512sum "$mirror/Linux-x86_64/$new/NVIDIA-Linux-x86_64-$new.run")
new_arm_512=$(sum_of sha512sum "$mirror/Linux-aarch64/$new/NVIDIA-Linux-aarch64-$new.run")
new_src_512=$(sum_of sha512sum "$mirror/NVIDIA-kernel-module-source/NVIDIA-kernel-module-source-$new.tar.xz")
new_src_256=$(sum_of sha256sum "$mirror/NVIDIA-kernel-module-source/NVIDIA-kernel-module-source-$new.tar.xz")
new_src_b2=$(sum_of b2sum "$mirror/NVIDIA-kernel-module-source/NVIDIA-kernel-module-source-$new.tar.xz")

make_fixture() {
  local dir="$1"
  rm -rf "$dir"
  for p in nvidia-utils nvidia-open-dkms lib32-nvidia-utils linux-omarchy-modules linux-omarchy-eevdf-modules linux-omarchy-muqss-modules linux-omarchy-aarch64-modules; do
    mkdir -p "$dir/$p"
  done
  cat > "$dir/nvidia-utils/PKGBUILD" <<EOF
pkgver=$old
pkgrel=2
sha512sums_x86_64=('$old_x86_512')
sha512sums_aarch64=('$old_arm_512')
EOF
  cat > "$dir/nvidia-open-dkms/PKGBUILD" <<EOF
pkgver=$old
pkgrel=3
sha512sums=('$old_src_512')
prepare() {
    # $old added GB20B to gpuIsPowerManagementUnsupported()
    true # previously $old
}
EOF
  cat > "$dir/lib32-nvidia-utils/PKGBUILD" <<EOF
pkgver=$old
pkgrel=4
sha512sums=('$old_x86_512')
EOF
  cat > "$dir/linux-omarchy-modules/PKGBUILD" <<EOF
pkgrel=6
_nvidiaver=$old
b2sums=('$old_src_b2')
EOF
  cat > "$dir/linux-omarchy-eevdf-modules/PKGBUILD" <<EOF
pkgrel=7
_nvidiaver=$old
sha256sums=('$old_src_256')
EOF
  cat > "$dir/linux-omarchy-muqss-modules/PKGBUILD" <<EOF
pkgrel=8
_nvidiaver=$old
sha256sums=('$old_src_256')
EOF
  cat > "$dir/linux-omarchy-aarch64-modules/PKGBUILD" <<EOF
pkgrel=22
_nvidiaver=$old
sha256sums=('$old_src_256')
EOF
}

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# 1. Historical comments naming the old release must not block a bump.
f1="$work/case1"
make_fixture "$f1"
PKGBUILDS="$f1" NVIDIA_DOWNLOADS="file://$mirror" "$BUMP" "$new" >/dev/null
grep -qxF "pkgver=$new" "$f1/nvidia-utils/PKGBUILD" || fail "nvidia-utils pkgver not bumped"
grep -qxF "pkgrel=1" "$f1/nvidia-open-dkms/PKGBUILD" || fail "nvidia-open-dkms pkgrel not reset"
grep -qxF "_nvidiaver=$new" "$f1/linux-omarchy-modules/PKGBUILD" || fail "linux-omarchy-modules _nvidiaver not bumped"
grep -qxF "pkgrel=7" "$f1/linux-omarchy-modules/PKGBUILD" || fail "linux-omarchy-modules pkgrel not incremented"
grep -qxF "pkgrel=23" "$f1/linux-omarchy-aarch64-modules/PKGBUILD" || fail "linux-omarchy-aarch64-modules pkgrel not incremented"
grep -qF "$new_x86_512" "$f1/nvidia-utils/PKGBUILD" || fail "x86_64 sha512 not swapped"
grep -qF "$new_arm_512" "$f1/nvidia-utils/PKGBUILD" || fail "aarch64 sha512 not swapped"
grep -qF "$new_src_512" "$f1/nvidia-open-dkms/PKGBUILD" || fail "open sha512 not swapped"
grep -qF "$new_src_256" "$f1/linux-omarchy-aarch64-modules/PKGBUILD" || fail "open sha256 not swapped"
grep -qF "$new_src_b2" "$f1/linux-omarchy-modules/PKGBUILD" || fail "open b2 not swapped"
grep -qF "# $old added GB20B" "$f1/nvidia-open-dkms/PKGBUILD" || fail "comment unexpectedly modified"

# 2. A real non-comment reference to the old version must still fail and leave the tree intact,
# even when >64 KiB of file follows it (catches grep -q + pipefail SIGPIPE misses on large kernels).
f2="$work/case2"
make_fixture "$f2"
printf 'depends=("foo=%s")\n' "$old" >> "$f2/linux-omarchy-aarch64-modules/PKGBUILD"
printf 'pad_line_to_exceed_64k_pipe_buffer=%060d\n' {1..2000} >> "$f2/linux-omarchy-aarch64-modules/PKGBUILD"
if PKGBUILDS="$f2" NVIDIA_DOWNLOADS="file://$mirror" "$BUMP" "$new" >/dev/null 2>&1; then
  fail "expected failure when non-comment line still names $old"
fi
grep -qxF "pkgver=$old" "$f2/nvidia-utils/PKGBUILD" || fail "failed bump modified tree"

# 3. A '#' inside a URL token (no preceding whitespace) is not a comment and must still fail.
f3="$work/case3"
make_fixture "$f3"
printf 'url="https://example.test/#%s"\n' "$old" >> "$f3/nvidia-utils/PKGBUILD"
if PKGBUILDS="$f3" NVIDIA_DOWNLOADS="file://$mirror" "$BUMP" "$new" >/dev/null 2>&1; then
  fail "expected failure when URL fragment still names $old"
fi
grep -qxF "pkgver=$old" "$f3/nvidia-utils/PKGBUILD" || fail "failed URL-fragment bump modified tree"

echo "PASS: bin/bump-nvidia handles comments and catches stale non-comment versions"
