#!/bin/bash
set -euo pipefail

# Every linux-omarchy-modules recipe builds its $kernel-nvidia-open modules from the
# driver nvidia-open-dkms ships, pinned to nvidia-utils, which
# lib32-nvidia-utils pins too. A driver update that misses one of them ships
# modules that no longer match nvidia-utils, a userspace pacman cannot
# install, or prebuilt modules without a fix the DKMS package carries.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
DKMS="$PKGBUILDS/nvidia-open-dkms"
KERNELS=(linux-omarchy-modules linux-omarchy-eevdf-modules linux-omarchy-muqss-modules linux-omarchy-aarch64-modules)
DRIVER=(nvidia-utils nvidia-open-dkms lib32-nvidia-utils)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Sourcing reads the recipes' variables without running any of their functions.
recipe() {
  (CARCH=$1; source "$2/PKGBUILD"; eval "$3")
}

version=$(recipe x86_64 "$PKGBUILDS/nvidia-utils" 'echo "$pkgver"')

for package in "${DRIVER[@]}"; do
  found=$(recipe x86_64 "$PKGBUILDS/$package" 'echo "$pkgver"')
  [[ $found == "$version" ]] || fail "$package is NVIDIA $found, nvidia-utils is $version"
done

for kernel in "${KERNELS[@]}"; do
  found=$(recipe x86_64 "$PKGBUILDS/$kernel" 'echo "$_nvidiaver"')
  [[ $found == "$version" ]] || fail "$kernel builds NVIDIA ${found:-nothing}, nvidia-utils is $version"
done

mapfile -t shared_patches < <(recipe x86_64 "$DKMS" 'printf "%s\n" "${source[@]##*/}"' | grep '\.patch$' || true)
mapfile -t arm_patches < <(recipe aarch64 "$DKMS" 'printf "%s\n" "${source_aarch64[@]##*/}"' | grep '\.patch$' || true)

for kernel in "${KERNELS[@]}"; do
  KERNEL="$PKGBUILDS/$kernel"
  if [[ $kernel == linux-omarchy-aarch64-modules ]]; then
    carch=aarch64
    expected=("${shared_patches[@]}" "${arm_patches[@]}")
  else
    carch=x86_64
    expected=("${shared_patches[@]}")
  fi

  mapfile -t kernel_sources < <(recipe "$carch" "$KERNEL" 'printf "%s\n" "${source[@]##*/}"')

  for patch in "${expected[@]}"; do
    copy="nvidia-$patch"
    printf '%s\n' "${kernel_sources[@]}" | grep -xF "$copy" >/dev/null || fail "$kernel does not build with $copy"
    cmp -s "$DKMS/$patch" "$KERNEL/$copy" || fail "$KERNEL/$copy differs from nvidia-open-dkms's $patch"
  done

  for source in "${kernel_sources[@]}"; do
    [[ $source == nvidia-*.patch ]] || continue
    ((${#expected[@]})) && printf '%s\n' "${expected[@]}" | grep -xF "${source#nvidia-}" >/dev/null || fail "$kernel carries $source, which nvidia-open-dkms does not apply for $carch"
  done
done

echo "NVIDIA $version in ${#DRIVER[@]} driver recipes and ${#KERNELS[@]} kernels, ${#shared_patches[@]} shared and ${#arm_patches[@]} ARM patches in step"
