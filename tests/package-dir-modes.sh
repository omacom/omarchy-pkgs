#!/bin/bash
# Verify omarchy/omarchy-settings PKGBUILDs normalize local OMARCHY_SRC modes
# and repair root-owned 0775 package directories during post_upgrade.
set -euo pipefail

BUILD_ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

pass() {
  echo "PASS: $*"
}

RECIPES=(omarchy omarchy-dev omarchy-settings omarchy-settings-dev)

# 1. prepare() normalizes a umask-0002 local OMARCHY_SRC checkout without
# mutating the caller's checkout.
src_tree=$scratch/omarchy-src
mkdir -p "$src_tree/sub/dir"
printf 'data\n' >"$src_tree/sub/dir/file.txt"
printf '#!/bin/sh\nexit 0\n' >"$src_tree/sub/dir/run.sh"
ln -s file.txt "$src_tree/sub/dir/link.txt"
chmod 0775 "$src_tree" "$src_tree/sub" "$src_tree/sub/dir" "$src_tree/sub/dir/run.sh"
chmod 0664 "$src_tree/sub/dir/file.txt"

for recipe in "${RECIPES[@]}"; do
  pkgbuild=$BUILD_ROOT/pkgbuilds/$recipe/PKGBUILD
  work=$scratch/prepare-$recipe
  mkdir -p "$work"
  (
    export CARCH=x86_64 OMARCHY_SRC=$src_tree srcdir=$work
    # shellcheck disable=SC1090 # Exercise each recipe's actual prepare().
    source "$pkgbuild"
    [[ ${install:-} == "$recipe.install" ]] ||
      fail "$recipe: install= is '${install:-}', expected '$recipe.install'"
    prepare
  )
  dst=$work/omarchy
  [[ $(stat -c %a "$dst/sub/dir") == 755 ]] || fail "$recipe: prepare() left dir mode $(stat -c %a "$dst/sub/dir")"
  [[ $(stat -c %a "$dst/sub/dir/file.txt") == 644 ]] || fail "$recipe: prepare() left file mode $(stat -c %a "$dst/sub/dir/file.txt")"
  [[ $(stat -c %a "$dst/sub/dir/run.sh") == 755 ]] || fail "$recipe: prepare() broke executable mode $(stat -c %a "$dst/sub/dir/run.sh")"
  [[ -L $dst/sub/dir/link.txt && $(readlink "$dst/sub/dir/link.txt") == file.txt ]] || fail "$recipe: prepare() broke symlink"
  [[ $(stat -c %a "$src_tree/sub/dir") == 775 && $(stat -c %a "$src_tree/sub/dir/file.txt") == 664 ]] ||
    fail "$recipe: prepare() mutated caller OMARCHY_SRC"
  pass "$recipe prepare() normalizes umask-0002 OMARCHY_SRC"
done

# 2. _package_dir_modes_repair() and post_upgrade() repair only root:root 775
# real directories owned by the package, stay idempotent, continue past a
# single chmod failure, and preserve post_install failure status.
for recipe in "${RECIPES[@]}"; do
  install_file=$BUILD_ROOT/pkgbuilds/$recipe/$recipe.install
  [[ -f $install_file ]] || fail "$recipe: missing $recipe.install"

  root=$scratch/repair-$recipe
  mkdir -p "$root/etc/intel_lpmd" "$root/etc/sudoers.d" "$root/etc/clean" \
    "$root/etc/non-root-uid" "$root/etc/non-root-gid" \
    "$root/usr/share/omarchy" "$root/usr/share/omarchy/with space" "$root/opt/ext-775"
  printf 'data\n' >"$root/etc/regular-file"
  ln -s "$root/opt/ext-775" "$root/etc/symlink-dir"

  chmod 0775 "$root/usr/share/omarchy" "$root/usr/share/omarchy/with space" "$root/etc/intel_lpmd" \
    "$root/etc/non-root-uid" "$root/etc/non-root-gid" "$root/opt/ext-775"
  chmod 0750 "$root/etc/sudoers.d"
  chmod 0755 "$root/etc/clean"
  chmod 0664 "$root/etc/regular-file"

  extracted=$root/extracted.sh
  {
    sed -n '/^_package_dir_modes_repair() {/,/^}/p' "$install_file"
    sed -n '/^post_install() {/,/^}/p' "$install_file"
    sed -n '/^post_upgrade() {/,/^}/p' "$install_file"
  } | sed \
    -e 's#/usr/bin/pacman#fixture_pacman#g' \
    -e 's#/usr/bin/stat#fixture_stat#g' \
    -e 's#/usr/bin/chmod#fixture_chmod#g' >"$extracted"

  grep -q '^_package_dir_modes_repair() {' "$extracted" ||
    fail "$recipe: missing _package_dir_modes_repair() in $recipe.install"
  grep -q '^post_install() {' "$extracted" ||
    fail "$recipe: missing post_install() in $recipe.install"
  grep -q '^post_upgrade() {' "$extracted" ||
    fail "$recipe: missing post_upgrade() in $recipe.install"
  if grep -v '^[[:space:]]*#' "$extracted" | grep -Eq "(^|[[:space:]\"('])/[A-Za-z]"; then
    fail "$recipe: unredirected host path in extracted repair hook"
  fi

  chmod_log=$root/chmod.log
  : >"$chmod_log"

  run_hook() { # run_hook <fn> [fail_path] [post_install_rc]
    local fn=$1 fail_path=${2:-} post_rc=${3:-0}
    (
      # shellcheck disable=SC2329 # Invoked by the sourced install script.
      fixture_pacman() {
        [[ $1 == -Qlq && $2 == "$recipe" ]] || return 2
        printf '%s\n' \
          "/" \
          "$root/usr/share/omarchy/" \
          "$root/usr/share/omarchy/with space/" \
          "$root/etc/intel_lpmd/" \
          "$root/etc/sudoers.d/" \
          "$root/etc/clean/" \
          "$root/etc/non-root-uid/" \
          "$root/etc/non-root-gid/" \
          "$root/etc/symlink-dir/" \
          "$root/etc/regular-file" \
          "$root/etc/missing-dir/"
      }
      # shellcheck disable=SC2329 # Invoked by the sourced install script.
      fixture_stat() {
        [[ $1 == -c && $2 == "%a %u %g %n" && $3 == -- ]] || return 2
        shift 3
        local target mode uid gid
        for target in "$@"; do
          uid=0 gid=0
          mode=$(/usr/bin/stat -c %a -- "$target") || continue
          case "$target" in
            "$root/etc/non-root-uid") uid=1000 ;;
            "$root/etc/non-root-gid") gid=1000 ;;
          esac
          printf '%s %s %s %s\n' "$mode" "$uid" "$gid" "$target"
        done
      }
      # shellcheck disable=SC2329 # Invoked by the sourced install script.
      fixture_chmod() {
        local target=${!#}
        printf '%s\n' "$target" >>"$chmod_log"
        if [[ -n $fail_path && $target == "$fail_path" ]]; then
          return 1
        fi
        /usr/bin/chmod "$@"
      }
      # shellcheck disable=SC2329 # Invoked by the sourced install script.
      _passwordless_package_transition() { return "$post_rc"; }
      # shellcheck disable=SC2329 # Invoked by the sourced install script.
      _etc_overrides_apply() { return 0; }
      # shellcheck disable=SC2329 # Invoked by the sourced install script.
      _docker_defaults_retire() { return 0; }
      # shellcheck disable=SC1090 # Generated above from the real install file.
      source "$extracted"
      "$fn"
    )
  }

  run_hook post_upgrade || fail "$recipe: post_upgrade returned non-zero on healthy fixture"
  [[ $(stat -c %a "$root/usr/share/omarchy") == 755 ]] || fail "$recipe: /usr/share/omarchy not repaired"
  [[ $(stat -c %a "$root/usr/share/omarchy/with space") == 755 ]] || fail "$recipe: spaced dir not repaired"
  [[ $(stat -c %a "$root/etc/intel_lpmd") == 755 ]] || fail "$recipe: /etc/intel_lpmd not repaired"
  [[ $(stat -c %a "$root/etc/sudoers.d") == 750 ]] || fail "$recipe: /etc/sudoers.d mode changed"
  [[ $(stat -c %a "$root/etc/clean") == 755 ]] || fail "$recipe: /etc/clean mode changed"
  [[ $(stat -c %a "$root/etc/non-root-uid") == 775 ]] || fail "$recipe: non-root uid dir touched"
  [[ $(stat -c %a "$root/etc/non-root-gid") == 775 ]] || fail "$recipe: non-root gid dir touched"
  [[ $(stat -c %a "$root/opt/ext-775") == 775 ]] || fail "$recipe: symlink target dir touched"
  [[ $(stat -c %a "$root/etc/regular-file") == 664 ]] || fail "$recipe: regular file touched"

  # Idempotent on second run: no chmod calls.
  : >"$chmod_log"
  run_hook post_upgrade || fail "$recipe: second post_upgrade returned non-zero"
  [[ ! -s $chmod_log ]] || fail "$recipe: second run invoked chmod: $(cat "$chmod_log")"

  # A single chmod failure still repairs later directories and reports failure.
  chmod 0775 "$root/usr/share/omarchy" "$root/etc/intel_lpmd"
  if run_hook _package_dir_modes_repair "$root/usr/share/omarchy"; then
    fail "$recipe: _package_dir_modes_repair masked chmod failure"
  fi
  [[ $(stat -c %a "$root/usr/share/omarchy") == 775 ]] || fail "$recipe: failed target unexpectedly changed"
  [[ $(stat -c %a "$root/etc/intel_lpmd") == 755 ]] || fail "$recipe: stopped repairing after first chmod failure"

  # post_install must also repair surviving 0775 directories (for channel switches).
  chmod 0775 "$root/usr/share/omarchy" "$root/etc/intel_lpmd"
  run_hook post_install || fail "$recipe: post_install returned non-zero on healthy fixture"
  [[ $(stat -c %a "$root/usr/share/omarchy") == 755 && $(stat -c %a "$root/etc/intel_lpmd") == 755 ]] ||
    fail "$recipe: post_install did not repair surviving 0775 directories"

  # Settings scriptlets must not let a clean repair hide a failed transition.
  if [[ $recipe == omarchy-settings* ]]; then
    chmod 0775 "$root/usr/share/omarchy"
    if run_hook post_upgrade "" 1 2>/dev/null; then
      fail "$recipe: post_upgrade masked _passwordless_package_transition failure"
    fi
    [[ $(stat -c %a "$root/usr/share/omarchy") == 755 ]] ||
      fail "$recipe: post_upgrade skipped repair when transition failed"
  fi

  pass "$recipe _package_dir_modes_repair and post_upgrade"
done
