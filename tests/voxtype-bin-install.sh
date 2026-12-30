#!/bin/bash
# voxtype-bin.install: verify unified 2.0 binary linking, 1.x legacy artifact
# cleanup (preserving 2.0 companions), and clean symlink removal on uninstall.
set -euo pipefail

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
INSTALL_SCRIPT="$REPO_ROOT/pkgbuilds/voxtype-bin/voxtype-bin.install"
TEST_ROOT=$(realpath "$(mktemp -d)")
trap 'rm -rf "$TEST_ROOT"' EXIT

fail() {
  echo "not ok - $1" >&2
  exit 1
}
pass() {
  echo "ok - $1"
}

# shellcheck source=/dev/null
source "$INSTALL_SCRIPT"

_backend_root="$TEST_ROOT/lib"
_bin_link="$TEST_ROOT/bin/voxtype"
_backend_state="$TEST_ROOT/backend-upgrade"
_check_cpu_floor() { :; }

mkdir -p "$TEST_ROOT/lib" "$TEST_ROOT/bin"
touch "$TEST_ROOT/lib/voxtype" \
  "$TEST_ROOT/lib/voxtype-osd" \
  "$TEST_ROOT/lib/voxtype-osd-gtk4" \
  "$TEST_ROOT/lib/voxtype-osd-quickshell" \
  "$TEST_ROOT/lib/voxtype-meetings-gtk4" \
  "$TEST_ROOT/lib/meeting-speaker-host"

# 1. Fresh install links /usr/bin/voxtype -> /usr/lib/voxtype/voxtype.
post_install >/dev/null
[[ -L $_bin_link && $(readlink "$_bin_link") == "$_backend_root/voxtype" ]] ||
  fail "post_install did not link $_bin_link -> $_backend_root/voxtype"
pass "post_install links unified binary"

# 2. Upgrade from 1.x symlink + ONNX/worker artifacts cleans legacy files and
#    replaces the symlink while keeping all 2.0 companion binaries intact.
mkdir -p "$TEST_ROOT/lib/migraphx" "$TEST_ROOT/lib/cuda-13" "$TEST_ROOT/lib/package-variants"
touch "$TEST_ROOT/lib/voxtype-avx2" \
  "$TEST_ROOT/lib/voxtype-vulkan" \
  "$TEST_ROOT/lib/voxtype-onnx-migraphx" \
  "$TEST_ROOT/lib/voxtype-gguf-worker" \
  "$TEST_ROOT/lib/voxtype-wrapper.sh" \
  "$TEST_ROOT/lib/migraphx/libort.so" \
  "$TEST_ROOT/lib/cuda-13/libort.so" \
  "$_backend_state"
ln -sf "$TEST_ROOT/lib/voxtype-onnx-migraphx" "$_bin_link"

pre_upgrade
[[ ! -e $_backend_state ]] || fail "pre_upgrade did not remove stale state marker"
pass "pre_upgrade clears stale 1.x upgrade marker"

post_upgrade >/dev/null
[[ -L $_bin_link && $(readlink "$_bin_link") == "$_backend_root/voxtype" ]] ||
  fail "post_upgrade did not relink 1.x symlink to unified binary"
for obsolete in voxtype-avx2 voxtype-vulkan voxtype-onnx-migraphx voxtype-gguf-worker voxtype-wrapper.sh migraphx cuda-13 package-variants; do
  [[ ! -e "$TEST_ROOT/lib/$obsolete" ]] || fail "post_upgrade left obsolete 1.x artifact: $obsolete"
done
for keep in voxtype voxtype-osd voxtype-osd-gtk4 voxtype-osd-quickshell voxtype-meetings-gtk4 meeting-speaker-host; do
  [[ -e "$TEST_ROOT/lib/$keep" ]] || fail "post_upgrade deleted 2.0 binary: $keep"
done
pass "post_upgrade replaces 1.x symlink, cleans 1.x artifacts, and preserves 2.0 companions"

# 3. Upgrade from a 1.x shell wrapper script replaces it with the unified link.
rm -f "$_bin_link"
printf '#!/bin/sh\nexec /usr/lib/voxtype/voxtype-onnx-avx2 "$@"\n' >"$_bin_link"
chmod 755 "$_bin_link"
post_upgrade >/dev/null
[[ -L $_bin_link && $(readlink "$_bin_link") == "$_backend_root/voxtype" ]] ||
  fail "post_upgrade did not replace 1.x wrapper script with unified link"
pass "post_upgrade replaces 1.x wrapper script"

# 4. post_remove removes the unified link but leaves an unrelated target alone.
post_remove
[[ ! -L $_bin_link && ! -e $_bin_link ]] || fail "post_remove left $_bin_link behind"
pass "post_remove removes unified symlink"

ln -sf /usr/local/bin/other-voxtype "$_bin_link"
post_remove
[[ -L $_bin_link && $(readlink "$_bin_link") == "/usr/local/bin/other-voxtype" ]] ||
  fail "post_remove deleted an unrelated symlink"
pass "post_remove preserves unrelated symlink"
