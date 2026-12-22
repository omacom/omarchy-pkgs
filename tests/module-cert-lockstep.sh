#!/bin/bash
set -euo pipefail

# Every linux-omarchy* kernel embeds Omarchy's pinned out-of-tree kernel module
# signing certificate in CONFIG_SYSTEM_TRUSTED_KEYS, matching
# release/modules-ca/omarchy-modules.pem byte-for-byte.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
CANONICAL="$REPO_ROOT/release/modules-ca/omarchy-modules.pem"
KERNELS=(
  linux-omarchy:x86_64
  linux-omarchy-eevdf:x86_64
  linux-omarchy-muqss:x86_64
  linux-omarchy-aarch64:aarch64
)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

[[ -f $CANONICAL ]] || fail "missing canonical certificate $CANONICAL"

for entry in "${KERNELS[@]}"; do
  kernel=${entry%:*}
  arch=${entry#*:}
  dir="$PKGBUILDS/$kernel"
  cert="$dir/omarchy-modules.pem"
  cfg="$dir/config.$arch"
  [[ -f $cert ]] || fail "$kernel is missing omarchy-modules.pem"
  cmp -s "$CANONICAL" "$cert" || fail "$cert differs from $CANONICAL"
  grep -qxF 'CONFIG_SYSTEM_TRUSTED_KEYS="certs/omarchy-modules.pem"' "$cfg" ||
    fail "$cfg does not set CONFIG_SYSTEM_TRUSTED_KEYS=\"certs/omarchy-modules.pem\""
  grep -qxF '# CONFIG_MODVERSIONS is not set' "$cfg" ||
    fail "$cfg must disable CONFIG_MODVERSIONS so vermagic enforces UTS_RELEASE with a persistent module key"
  grep -qF 'certs/omarchy-modules.pem' "$dir/PKGBUILD" ||
    fail "$dir/PKGBUILD does not stage certs/omarchy-modules.pem"
done

echo "omarchy-modules.pem and CONFIG_SYSTEM_TRUSTED_KEYS verified in ${#KERNELS[@]} kernels"
