#!/bin/bash
# A dependency rebuild can take the same release number as a pending patch.
# Pacman must see an upgrade from the version on the target branch.
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
source pkgbuilds/hyprland/PKGBUILD
version="$pkgver-$pkgrel"
# Use the full push range when available. Local runs can use the first parent.
base=${BASE:-${PUSH_BEFORE:-}}
if [[ -z $base || $base =~ ^0+$ ]]; then
  base=$(git -c safe.directory="$PWD" rev-parse --verify --quiet HEAD^1 2>/dev/null || true)
fi
base_version=0.57.2-34
if [[ -n $base ]]; then
  recipe=$(git -c safe.directory="$PWD" show "$base:pkgbuilds/hyprland/PKGBUILD")
  if git -c safe.directory="$PWD" diff --quiet "$base" -- pkgbuilds/hyprland/PKGBUILD 'pkgbuilds/hyprland/*.patch'; then
    exit 0
  fi
  base_version=$(source /dev/stdin <<<"$recipe"; echo "$pkgver-$pkgrel")
fi

comparison=$(vercmp "$version" "$base_version")
if (( comparison <= 0 )); then
  echo "Hyprland changes need a newer package than $base_version, got $version" >&2
  exit 1
fi
