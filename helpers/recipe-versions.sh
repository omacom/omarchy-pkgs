#!/bin/bash
# Read a recipe's package names and versions for one architecture.
# Sourced by bin/check-shadowed and bin/check-published.

# The PKGBUILD is the only place pkgname and epoch are recorded, and makepkg
# sources it too, so read it the same way rather than parsing it by hand. That
# means supplying the variables makepkg exports: three PKGBUILDs here read CARCH
# or SRCDEST at the top level.
#
# It runs in a fresh bash with nothing of this script's own, which a PKGBUILD
# could test for to declare a different arch=() here than in a build. Its stdin
# is empty: the callers read the recipes from stdin, and a PKGBUILD that
# reads would swallow the ones after it.
#
# shellcheck disable=SC2016 # expanded by the inner bash
read_pkgbuild='
  cd "$1" || exit 1
  CARCH="$2" SRCDEST="$PWD" startdir="$PWD" srcdir="$PWD/src" pkgdir="$PWD/pkg"

  source PKGBUILD 2>/dev/null
  status=$?

  # A PKGBUILD that failed partway can leave a stale pkgver assigned from the
  # lines that did run, so the status decides this rather than the variables.
  [[ $status -eq 0 ]] || exit 1
  [[ -n "${pkgname:-}" && -n "${pkgver:-}" && -n "${pkgrel:-}" ]] || exit 1

  # A recipe that does not build for this architecture publishes nothing that
  # could replace the build upstream ships here. It says so, because empty
  # output means the PKGBUILD could not be read.
  if [[ " ${arch[*]:-} " != *" $2 "* && " ${arch[*]:-} " != *" any "* ]]; then
    echo "-"
    exit 0
  fi

  version="${pkgver}-${pkgrel}"
  [[ -n "${epoch:-}" ]] && version="${epoch}:${version}"

  for name in "${pkgname[@]}"; do
    echo "$name $version"
  done
'

package_versions() {
  env -i PATH="$PATH" HOME="$HOME" bash -c "$read_pkgbuild" read-pkgbuild "$1" "$2" </dev/null
}
