#!/bin/bash
# A dependency rebuild can take the same release number as a pending patch.
# Pacman must see an upgrade from the version on the target branch.
set -euo pipefail

recipe_version() {
  local epoch="" pkgver pkgrel
  # shellcheck source=/dev/null
  source /dev/stdin
  echo "${epoch:+$epoch:}$pkgver-$pkgrel"
}

check_release() {
  local base=${BASE:-${PUSH_BEFORE:-}} recipe changes version base_version comparison
  local -a git_cmd=(git -c safe.directory="$PWD")
  # Use the full push range when available. Local runs can use the first parent.
  if [[ -z $base || $base =~ ^0+$ ]]; then
    base=$("${git_cmd[@]}" rev-parse --verify --quiet HEAD^1 2>/dev/null || true)
  fi
  if [[ -z $base ]]; then
    echo "No parent commit available. Set BASE to the commit to compare against." >&2
    return 1
  fi

  changes=$("${git_cmd[@]}" diff --name-only "$base" -- pkgbuilds/hyprland/PKGBUILD 'pkgbuilds/hyprland/*.patch')
  [[ -n $changes ]] || return 0
  recipe=$("${git_cmd[@]}" show "$base:pkgbuilds/hyprland/PKGBUILD")
  base_version=$(recipe_version <<<"$recipe")
  version=$(recipe_version <pkgbuilds/hyprland/PKGBUILD)
  comparison=$(vercmp "$version" "$base_version")
  if (( comparison <= 0 )); then
    echo "Hyprland changes need a newer package than $base_version, got $version" >&2
    return 1
  fi
}

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
check_release

# A patch followed by an unrelated commit must still be checked against the
# pre-push version. A checkout without a parent must never guess that version.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
unset BASE PUSH_BEFORE
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE
git init -q
git config user.name fixture
git config user.email fixture@example.invalid
mkdir -p pkgbuilds/hyprland
printf 'epoch=1\npkgver=1\npkgrel=1\n' >pkgbuilds/hyprland/PKGBUILD
git add .
git commit -qm base
if check_release 2>err || ! grep -q BASE err; then
  echo "Missing history should require BASE" >&2
  exit 1
fi
PUSH_BEFORE=$(git rev-parse HEAD)
touch pkgbuilds/hyprland/change.patch
git add pkgbuilds
git commit -qm patch
git commit --allow-empty -qm unrelated
if check_release 2>err || ! grep -q 'need a newer package' err; then
  echo "The full push should reject a patch at the same release" >&2
  exit 1
fi
BASE=HEAD^1 check_release
printf 'pkgver=1\npkgrel=2\n' >pkgbuilds/hyprland/PKGBUILD
if check_release 2>err || ! grep -q 'need a newer package' err; then
  echo "A higher release should not hide a lower epoch" >&2
  exit 1
fi
echo epoch=1 >>pkgbuilds/hyprland/PKGBUILD
check_release
