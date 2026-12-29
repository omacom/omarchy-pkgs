#!/bin/bash
# Usage: package-pr-groups.sh BRANCH_PREFIX PATCH_OUT
#
# Run from the repository root after a sync has rewritten recipes in the
# working tree. Writes those changes to PATCH_OUT and prints, as one JSON
# line, the PRs they split into: [{"branch": ..., "packages": "a b"}, ...].
#
# One PR per package, so a package whose build fails holds back only itself.
# A group holding a package listed in EFI_PACKAGES (auto-merge-pr.cjs) always
# carries "review": true. A package marked "review": true in package.json
# carries "review": true on upstream syncs and for rebuild-only packages (no
# upstream watch or hook); dependency-only rebuilds (auto/sync-rebuilds) for
# non-EFI upstream-tracked packages auto-merge once green because their
# upstream sources and checksums did not change. package-prs.yml opens any
# group carrying "review": true as a draft without arming auto-merge.
# Packages pinned from the same upstream branch (omarchy-dev and
# omarchy-settings-dev) share a PR: sync-upstream moves them in lockstep, and
# merging one without the other would ship the pair from different commits.
# So do packages naming the same "lockstep" group, such as the NVIDIA driver
# and the kernels that build its modules: bin/bump-nvidia moves them together.
# Branch names come from sync-pr-branch.sh, so a scheduled run and a dispatch
# naming the same packages update the same PR.
set -euo pipefail

prefix=${1:?branch prefix required}
patch=${2:?patch path required}
scripts=$(cd "$(dirname "$0")" && pwd)

git diff --binary -- pkgbuilds > "$patch"

mapfile -t changed_pkgs < <(git diff --name-only -- pkgbuilds | cut -d/ -f2 | sort -u)
declare -A pkg_key=() members=() review=()
for package in "${changed_pkgs[@]}"; do
  [[ -f "pkgbuilds/$package/.omarchy/package.json" ]] || continue
  key=$(jq -r '(.lockstep | strings | "lockstep:\(.)") // (.upstream.watch? | objects | select(has("git_branch")) | "\(.git_branch)#\(.branch)") // empty' \
    "pkgbuilds/$package/.omarchy/package.json" 2>/dev/null || true)
  pkg_key["$package"]="${key:-$package}"
done
# Unify PR groups for changed rebuild_in_pr packages and all their changed triggers.
for (( pass = 0; pass < ${#changed_pkgs[@]}; pass++ )); do
  changed_pass=0
  for package in "${changed_pkgs[@]}"; do
    [[ -f "pkgbuilds/$package/.omarchy/package.json" ]] || continue
    [[ $(jq -r '.rebuild_in_pr == true' "pkgbuilds/$package/.omarchy/package.json" 2>/dev/null) == true ]] || continue
    while IFS= read -r trig; do
      [[ -n "$trig" && -n "${pkg_key[$trig]:-}" ]] || continue
      k_pkg="${pkg_key[$package]}"
      k_trig="${pkg_key[$trig]}"
      if [[ "$k_pkg" != "$k_trig" ]]; then
        if [[ "$k_trig" == *:* || "$k_trig" == *#* ]]; then
          keep="$k_trig"; drop="$k_pkg"
        elif [[ "$k_pkg" == *:* || "$k_pkg" == *#* ]]; then
          keep="$k_pkg"; drop="$k_trig"
        elif [[ "$k_trig" < "$k_pkg" ]]; then
          keep="$k_trig"; drop="$k_pkg"
        else
          keep="$k_pkg"; drop="$k_trig"
        fi
        for other in "${changed_pkgs[@]}"; do
          [[ "${pkg_key[$other]:-}" == "$drop" ]] && pkg_key["$other"]="$keep"
        done
        changed_pass=1
      fi
    done < <(jq -r '(.rebuild_on // [])[]' "pkgbuilds/$package/.omarchy/package.json" 2>/dev/null || true)
  done
  (( changed_pass )) || break
done
efi_list=$(node -e 'const { EFI_PACKAGES } = require(process.argv[1]); if (!(EFI_PACKAGES instanceof Set) || !EFI_PACKAGES.size) process.exit(1); for (const p of EFI_PACKAGES) console.log(p);' "$scripts/auto-merge-pr.cjs")
declare -A efi_pkgs=()
while IFS= read -r pkg; do
  [[ -n "$pkg" ]] || continue
  efi_pkgs["$pkg"]=1
done <<<"$efi_list"

for package in "${changed_pkgs[@]}"; do
  key="${pkg_key[$package]:-$package}"
  members["$key"]+="$package "
  if [[ -n "${efi_pkgs[$package]:-}" ]]; then
    review["$key"]=1
  elif [[ $(jq -r '.review == true' "pkgbuilds/$package/.omarchy/package.json" 2>/dev/null) == true ]]; then
    if [[ $prefix != auto/sync-rebuilds ]] || {
      [[ ! -f "pkgbuilds/$package/.omarchy/upstream.sh" ]] &&
      [[ $(jq -r '(.upstream? | type == "object" and (.watch? | type == "object"))' "pkgbuilds/$package/.omarchy/package.json" 2>/dev/null) != true ]]
    }; then
      review["$key"]=1
    fi
  fi
done

groups='[]'
for key in "${!members[@]}"; do
  read -r -a packages <<<"${members[$key]}"
  branch=$("$scripts/sync-pr-branch.sh" "$prefix" "${packages[@]}" | sed -n 's/^branch=//p')
  groups=$(jq -c --arg branch "$branch" --arg packages "${packages[*]}" --arg review "${review[$key]:-}" \
    '. + [{branch: $branch, packages: $packages} + (if $review == "" then {} else {review: true} end)]' <<<"$groups")
done
jq -c 'sort_by(.branch)' <<<"$groups"
