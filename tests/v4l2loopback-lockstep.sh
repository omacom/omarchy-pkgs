#!/bin/bash
set -euo pipefail
shopt -s inherit_errexit

# Every linux-omarchy*-modules recipe builds v4l2loopback as a prebuilt split
# package ($kernel-v4l2loopback) providing V4L2LOOPBACK-MODULE. Keep the
# upstream version, tarball source, checksums, split declaration, and virtual
# provide in step across all four module recipes. Kernel pins are checked by
# tests/kernel-modules-lockstep.sh.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
MODULES=(
  linux-omarchy-modules:x86_64:linux-omarchy-v4l2loopback
  linux-omarchy-eevdf-modules:x86_64:linux-omarchy-eevdf-v4l2loopback
  linux-omarchy-muqss-modules:x86_64:linux-omarchy-muqss-v4l2loopback
  linux-omarchy-aarch64-modules:aarch64:linux-omarchy-v4l2loopback
)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Source a module recipe once and emit tagged metadata.
read_recipe() {
  (
    set -euo pipefail
    export CARCH=$2
    local split=$3
    local _v4l2loopbackver=""
    local pkgname=() source=() sha256sums=() b2sums=()
    # shellcheck source=/dev/null
    source "$1/PKGBUILD"
    printf 'ver=%s\n' "$_v4l2loopbackver"
    local item i
    for item in "${pkgname[@]}"; do
      printf 'pkgname=%s\n' "$item"
    done
    for i in "${!source[@]}"; do
      item=${source[$i]}
      case ${item%%::*} in
        v4l2loopback-*.tar.*)
          printf 'tarball=%s\n' "$item"
          printf 'sha256=%s\n' "${sha256sums[$i]:-}"
          printf 'b2=%s\n' "${b2sums[$i]:-}"
          ;;
      esac
    done
    if declare -F "package_${split}" >/dev/null; then
      # Match makepkg split-package scope so $pkgname expands to the split name.
      pkgname=("$split")
      local fn_body line trimmed provides=()
      fn_body=$(declare -f "package_${split}")
      while IFS= read -r line; do
        trimmed=${line#"${line%%[![:space:]]*}"}
        case $trimmed in
          provides=\(*|provides+=\(*)
            eval "$trimmed"
            ;;
        esac
      done <<<"$fn_body"
      for item in "${provides[@]}"; do
        printf 'provides=%s\n' "$item"
      done
    fi
  )
}

ref_mod=""
ref_ver=""
ref_tarball=""
ref_sha256=""
ref_b2=""

for entry in "${MODULES[@]}"; do
  IFS=: read -r mod carch split <<<"$entry"
  meta=$(read_recipe "$PKGBUILDS/$mod" "$carch" "$split")

  ver=""
  tarball=""
  sha256=""
  b2=""
  has_split=0
  has_provides=0

  while IFS= read -r line; do
    case $line in
      ver=*) ver=${line#ver=} ;;
      tarball=*) [[ -z $tarball ]] || fail "$mod declares multiple v4l2loopback tarballs"; tarball=${line#tarball=} ;;
      sha256=*) sha256=${line#sha256=} ;;
      b2=*) b2=${line#b2=} ;;
      pkgname="$split") has_split=1 ;;
      provides=V4L2LOOPBACK-MODULE|provides=V4L2LOOPBACK-MODULE=?*) has_provides=1 ;;
    esac
  done <<<"$meta"

  [[ -n $ver ]] || fail "$mod has empty _v4l2loopbackver"
  [[ -n $tarball ]] || fail "$mod has no v4l2loopback tarball source"
  [[ $tarball == "v4l2loopback-${ver}.tar."* ]] ||
    fail "$mod v4l2loopback source ($tarball) does not match _v4l2loopbackver ($ver)"
  [[ -n $sha256 || -n $b2 ]] || fail "$mod has no checksum for $tarball"
  (( has_split )) || fail "$mod does not declare split package $split"
  (( has_provides )) || fail "$mod:$split does not provide V4L2LOOPBACK-MODULE"

  if [[ -z $ref_mod ]]; then
    ref_mod=$mod
    ref_ver=$ver
    ref_tarball=$tarball
    ref_sha256=$sha256
    ref_b2=$b2
    continue
  fi

  [[ $ver == "$ref_ver" ]] || fail "$mod builds v4l2loopback $ver, $ref_mod builds $ref_ver"
  [[ $tarball == "$ref_tarball" ]] || fail "$mod fetches $tarball, $ref_mod fetches $ref_tarball"
  [[ $sha256 == "$ref_sha256" ]] || fail "$mod sha256 for $tarball differs from $ref_mod"
  [[ $b2 == "$ref_b2" ]] || fail "$mod b2sum for $tarball differs from $ref_mod"
done

echo "v4l2loopback $ref_ver in step across ${#MODULES[@]} module recipes"
