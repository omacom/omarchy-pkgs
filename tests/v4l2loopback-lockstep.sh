#!/bin/bash
set -euo pipefail
shopt -s inherit_errexit

# Every Omarchy kernel recipe builds v4l2loopback as a prebuilt split package
# ($kernel-v4l2loopback) providing V4L2LOOPBACK-MODULE. Keep the upstream
# version, tarball source, checksums, split declaration, kernel pin, and
# virtual provide in step across all five kernels.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
KERNELS=(
  linux-omarchy:x86_64:linux-omarchy-v4l2loopback
  linux-omarchy-eevdf:x86_64:linux-omarchy-eevdf-v4l2loopback
  linux-omarchy-muqss:x86_64:linux-omarchy-muqss-v4l2loopback
  linux-omarchy-aarch64:aarch64:linux-omarchy-v4l2loopback
  linux-aurora:aarch64:linux-aurora-v4l2loopback:nob2
)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Source a recipe once and emit tagged lines so read errors always propagate.
read_recipe() {
  (
    set -euo pipefail
    export CARCH=$2
    local split=$3
    local pkgbase="" _kernel="" epoch="" pkgver="" pkgrel="" _v4l2loopbackver=""
    local pkgname=() source=() sha256sums=() b2sums=()
    # shellcheck source=/dev/null
    source "$1/PKGBUILD"
    printf 'ver=%s\n' "$_v4l2loopbackver"
    printf 'kpin=%s=%s%s-%s\n' "${_kernel:-$pkgbase}" "${epoch:+$epoch:}" "$pkgver" "$pkgrel"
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
      local fn_body line trimmed provides=() depends=()
      fn_body=$(declare -f "package_${split}")
      while IFS= read -r line; do
        trimmed=${line#"${line%%[![:space:]]*}"}
        case $trimmed in
          provides=\(*|provides+=\(*|depends=\(*|depends+=\(*)
            eval "$trimmed"
            ;;
        esac
      done <<<"$fn_body"
      for item in "${provides[@]}"; do
        printf 'provides=%s\n' "$item"
      done
      for item in "${depends[@]}"; do
        printf 'depends=%s\n' "$item"
      done
    fi
  )
}

ref_kernel=""
ref_ver=""
ref_tarball=""
ref_sha256=""
ref_b2=""
ref_b2_kernel=""

for entry in "${KERNELS[@]}"; do
  IFS=: read -r kernel carch split opts <<<"$entry"
  KERNEL="$PKGBUILDS/$kernel"
  meta=$(read_recipe "$KERNEL" "$carch" "$split")

  ver=""
  kpin=""
  tarball=""
  sha256=""
  b2=""
  has_split=0
  has_provides=0
  has_kpin=0

  while IFS= read -r line; do
    case $line in
      ver=*) ver=${line#ver=} ;;
      kpin=*) kpin=${line#kpin=} ;;
      tarball=*) [[ -z $tarball ]] || fail "$kernel declares multiple v4l2loopback tarballs"; tarball=${line#tarball=} ;;
      sha256=*) sha256=${line#sha256=} ;;
      b2=*) b2=${line#b2=} ;;
      pkgname="$split") has_split=1 ;;
      provides=V4L2LOOPBACK-MODULE|provides=V4L2LOOPBACK-MODULE=?*) has_provides=1 ;;
      depends=*) [[ ${line#depends=} == "$kpin" ]] && has_kpin=1 ;;
    esac
  done <<<"$meta"

  [[ -n $ver ]] || fail "$kernel has empty _v4l2loopbackver"
  [[ -n $tarball ]] || fail "$kernel has no v4l2loopback tarball source"
  [[ $tarball == "v4l2loopback-${ver}.tar."* ]] ||
    fail "$kernel v4l2loopback source ($tarball) does not match _v4l2loopbackver ($ver)"
  [[ -n $sha256 ]] || fail "$kernel has no sha256sum for $tarball"
  if [[ $opts != nob2 ]]; then
    [[ -n $b2 ]] || fail "$kernel has no b2sum for $tarball"
  fi
  (( has_split )) || fail "$kernel does not declare split package $split"
  (( has_provides )) || fail "$kernel:$split does not provide V4L2LOOPBACK-MODULE"
  (( has_kpin )) || fail "$kernel:$split does not pin $kpin in depends"

  if [[ -z $ref_kernel ]]; then
    ref_kernel=$kernel
    ref_ver=$ver
    ref_tarball=$tarball
    ref_sha256=$sha256
  else
    [[ $ver == "$ref_ver" ]] || fail "$kernel builds v4l2loopback $ver, $ref_kernel builds $ref_ver"
    [[ $tarball == "$ref_tarball" ]] || fail "$kernel fetches $tarball, $ref_kernel fetches $ref_tarball"
    [[ $sha256 == "$ref_sha256" ]] || fail "$kernel sha256 for $tarball differs from $ref_kernel"
  fi

  if [[ $opts != nob2 ]]; then
    if [[ -z $ref_b2_kernel ]]; then
      ref_b2_kernel=$kernel
      ref_b2=$b2
    else
      [[ $b2 == "$ref_b2" ]] || fail "$kernel b2sum for $tarball differs from $ref_b2_kernel"
    fi
  fi
done

echo "v4l2loopback $ref_ver in step across ${#KERNELS[@]} kernels"
