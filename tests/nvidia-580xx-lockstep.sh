#!/bin/bash
set -euo pipefail
shopt -s inherit_errexit

# Every x86_64 linux-omarchy-modules recipe builds its $kernel-nvidia-580xx modules from
# the closed R580 driver that nvidia-580xx-utils ships (with the same kernel
# patches in the same order), and lib32-nvidia-580xx-utils pins the same release.
# A driver update that misses any of them ships modules that no longer match
# nvidia-580xx-utils or lack a fix nvidia-580xx-dkms carries.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
UTILS="$PKGBUILDS/nvidia-580xx-utils"
KERNELS=(linux-omarchy-modules linux-omarchy-eevdf-modules linux-omarchy-muqss-modules)
SIBLINGS=(lib32-nvidia-580xx-utils)
export CARCH=x86_64

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Source a recipe once and emit tagged lines so read errors always propagate.
read_recipe() {
  (
    set -euo pipefail
    local pkgver="" _nvidia580ver="" pkgname=() source=()
    # shellcheck source=/dev/null
    source "$1/PKGBUILD"
    printf 'pkgver=%s\n' "$pkgver"
    printf 'nvidia580ver=%s\n' "$_nvidia580ver"
    local item
    for item in "${pkgname[@]}"; do
      printf 'pkgname=%s\n' "$item"
    done
    for item in "${source[@]}"; do
      item=${item%%::*}
      printf 'source=%s\n' "${item##*/}"
    done
  )
}

utils_meta=$(read_recipe "$UTILS")
version=""
utils_patches=()
while IFS= read -r line; do
  case $line in
    pkgver=*) version=${line#pkgver=} ;;
    source=*.patch) utils_patches+=("${line#source=}") ;;
  esac
done <<<"$utils_meta"
[[ -n $version ]] || fail "nvidia-580xx-utils has empty pkgver"

for package in "${SIBLINGS[@]}"; do
  meta=$(read_recipe "$PKGBUILDS/$package")
  found=""
  while IFS= read -r line; do
    [[ $line == pkgver=* ]] && found=${line#pkgver=}
  done <<<"$meta"
  [[ $found == "$version" ]] || fail "$package is NVIDIA 580xx $found, nvidia-580xx-utils is $version"
done

for kernel in "${KERNELS[@]}"; do
  KERNEL="$PKGBUILDS/$kernel"
  meta=$(read_recipe "$KERNEL")
  found=""
  has_split=0
  kernel_patches=()
  while IFS= read -r line; do
    case $line in
      nvidia580ver=*) found=${line#nvidia580ver=} ;;
      pkgname="${kernel%-modules}-nvidia-580xx") has_split=1 ;;
      source=nvidia580-*.patch) kernel_patches+=("${line#source=}") ;;
    esac
  done <<<"$meta"

  [[ $found == "$version" ]] || fail "$kernel builds NVIDIA 580xx ${found:-nothing}, nvidia-580xx-utils is $version"
  (( has_split )) || fail "$kernel does not declare split package ${kernel%-modules}-nvidia-580xx"

  expected_patches=()
  for patch in "${utils_patches[@]}"; do
    expected_patches+=("nvidia580-$patch")
  done

  if [[ ${#kernel_patches[@]} -ne ${#expected_patches[@]} ]]; then
    fail "$kernel carries ${#kernel_patches[@]} nvidia580 patches, expected ${#expected_patches[@]}"
  fi
  for i in "${!expected_patches[@]}"; do
    if [[ ${kernel_patches[$i]} != "${expected_patches[$i]}" ]]; then
      fail "$kernel patch #$((i + 1)) is ${kernel_patches[$i]}, expected ${expected_patches[$i]}"
    fi
    cmp -s "$UTILS/${utils_patches[$i]}" "$KERNEL/${kernel_patches[$i]}" ||
      fail "$KERNEL/${kernel_patches[$i]} differs from nvidia-580xx-utils's ${utils_patches[$i]}"
  done
done

echo "NVIDIA 580xx $version in $((1 + ${#SIBLINGS[@]})) driver recipes and ${#KERNELS[@]} kernels, ${#utils_patches[@]} patches in step"
