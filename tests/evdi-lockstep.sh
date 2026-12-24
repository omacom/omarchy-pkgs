#!/bin/bash
set -euo pipefail

# The x86_64 modules recipes build one evdi release, so every Omarchy kernel
# loads the same module whichever of them is booted.

REPO_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
PKGBUILDS=${1:-"$REPO_ROOT/pkgbuilds"}
RECIPES=(linux-omarchy-modules linux-omarchy-eevdf-modules)

fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Sourcing reads the recipes' variables without running any of their functions.
recipe() {
  (CARCH=x86_64; source "$1/PKGBUILD"; eval "$2")
}

version=$(recipe "$PKGBUILDS/${RECIPES[0]}" 'echo "$_evdiver"')
[[ -n $version ]] || fail "${RECIPES[0]} builds no evdi"

for name in "${RECIPES[@]:1}"; do
  found=$(recipe "$PKGBUILDS/$name" 'echo "$_evdiver"')
  [[ $found == "$version" ]] || fail "$name builds evdi ${found:-nothing}, ${RECIPES[0]} builds $version"
done

# Each kernel's evdi package must be built, put its module ahead of DKMS's for
# its kernel only, keep evdi-dkms off that kernel only, and hand that kernel,
# and no other, back to evdi-dkms when it is removed.
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

# Sets up a scratch tree holding the recipe's kernel and stock Arch's, an
# evdi-dkms source and a held pacman lock, with dkms stubbed to log its calls
# and exit with $1, and logger stubbed to log its messages.
prepare() {
  local status=$1 k
  root="$scratch/root"
  rm -rf "$root" "$scratch/bin"
  mkdir -p "$root/usr/src/evdi-$version" "$root/var/lib/pacman" "$scratch/bin"
  touch "$root/usr/src/evdi-$version/dkms.conf" "$root/var/lib/pacman/db.lck"
  for k in "7.3.11-1-omarchy:$kernel" "7.3.11-arch1-1:linux"; do
    mkdir -p "$root/usr/lib/modules/${k%%:*}/build/include" "$root/usr/lib/modules/${k%%:*}/kernel"
    echo "${k#*:}" >"$root/usr/lib/modules/${k%%:*}/pkgbase"
  done
  printf '#!/bin/sh\necho "$*" >>"%s/dkms.log"\necho "dkms failed" >&2\nexit %s\n' "$scratch" "$status" >"$scratch/bin/dkms"
  printf '#!/bin/sh\necho "$*" >>"%s/logger.log"\n' "$scratch" >"$scratch/bin/logger"
  chmod +x "$scratch/bin/dkms" "$scratch/bin/logger"
  : >"$scratch/dkms.log"
  : >"$scratch/logger.log"
}

post_remove_in() {
  (PATH="$scratch/bin:$PATH" EVDI_INSTALL_ROOT=$root; export PATH EVDI_INSTALL_ROOT
    source "$1"; post_remove) >"$scratch/stdout" 2>&1
}

# Waits up to 10 seconds for a file to be non-empty.
wait_for() {
  local tries=100
  until [[ -s $1 ]] || ((tries-- == 0)); do sleep 0.1; done
  [[ -s $1 ]]
}

for name in "${RECIPES[@]}"; do
  kernel=${name%-modules}
  recipe "$PKGBUILDS/$name" "[[ \" \${pkgname[*]} \" == *\" $kernel-evdi \"* ]]" ||
    fail "$name does not build $kernel-evdi"
  body=$(recipe "$PKGBUILDS/$name" 'declare -f _package-evdi') ||
    fail "$name has no _package-evdi"
  grep -qF 'override evdi $kver extramodules' <<<"$body" &&
    grep -qF 'usr/lib/depmod.d/$_kernel-evdi.conf' <<<"$body" ||
    fail "$name: evdi has no depmod override for its kernel"
  grep -qF 'BUILD_EXCLUSIVE_KERNEL="^$"' <<<"$body" &&
    grep -qF 'etc/dkms/evdi--$kver.conf' <<<"$body" ||
    fail "$name: evdi does not keep evdi-dkms off its kernel"
  grep -qF 'install=evdi.install' <<<"$body" ||
    fail "$name: evdi has no removal scriptlet"

  install="$PKGBUILDS/$name/evdi.install"
  expected="install evdi/$version -k 7.3.11-1-omarchy"

  # Removed on its own: nothing runs until pacman lets go of its lock, then
  # only this package's kernel gets evdi-dkms back.
  prepare 0
  post_remove_in "$install" || fail "$name: post_remove failed"
  grep -q "evdi-dkms $version will be reinstalled for 7.3.11-1-omarchy" "$scratch/stdout" &&
    ! grep -q arch1 "$scratch/stdout" ||
    fail "$name: post_remove does not announce the reinstall for its kernel only: $(<"$scratch/stdout")"
  sleep 1.5
  [[ ! -s $scratch/dkms.log ]] || fail "$name: evdi-dkms reinstalled while pacman held its lock"
  rm "$root/var/lib/pacman/db.lck"
  wait_for "$scratch/dkms.log" || fail "$name: evdi-dkms never reinstalled after pacman finished"
  sleep 0.5
  [[ $(<"$scratch/dkms.log") == "$expected" ]] ||
    fail "$name: post_remove ran [$(paste -sd';' "$scratch/dkms.log")], expected [$expected] only"

  # Removed with its kernel: the kernel is gone by the time pacman finishes.
  prepare 0
  post_remove_in "$install" || fail "$name: post_remove failed"
  rm -rf "$root/usr/lib/modules/7.3.11-1-omarchy"
  rm "$root/var/lib/pacman/db.lck"
  sleep 2.5
  [[ ! -s $scratch/dkms.log ]] ||
    fail "$name: evdi-dkms reinstalled into a kernel removed in the same transaction"

  # A failed reinstall is logged, since pacman has already returned.
  prepare 1
  rm "$root/var/lib/pacman/db.lck"
  post_remove_in "$install" || fail "$name: post_remove failed when dkms did"
  wait_for "$scratch/logger.log" &&
    grep -q "evdi-dkms $version did not install for 7.3.11-1-omarchy.*dkms failed" "$scratch/logger.log" ||
    fail "$name: a failed evdi-dkms reinstall is not logged"

  # Exit 77 means the package is back and excludes its kernel again.
  prepare 77
  rm "$root/var/lib/pacman/db.lck"
  post_remove_in "$install" || fail "$name: post_remove failed"
  wait_for "$scratch/dkms.log" || fail "$name: evdi-dkms never reinstalled"
  sleep 0.5
  [[ ! -s $scratch/logger.log ]] || fail "$name: a reinstalled package's exclusion was logged as a failure"
done

echo "evdi $version in step across ${#RECIPES[@]} modules recipes"
