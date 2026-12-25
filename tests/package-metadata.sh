#!/bin/bash
# Every package's .omarchy/package.json passes validate_package_metadata,
# a fast-ring package that declares rebuild_on is refused (the fast ring
# ships one edge build to every channel, so nothing rebuilds it when a
# dependency moves), and so is the retired channels key. "review" is a
# boolean for a package with an upstream watch, and never with auto_merge.
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
source "$ROOT/helpers/package-metadata.sh"
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; exit 1; }

workers=$(nproc 2>/dev/null || echo 1)
if [[ -r /sys/fs/cgroup/cpu.max ]]; then
  read -r quota period < /sys/fs/cgroup/cpu.max || true
  if [[ "${quota:-max}" != "max" && -n "${period:-}" && "$period" -gt 0 ]]; then
    q=$(( (quota + period - 1) / period ))
    (( q < 1 )) && q=1
    (( q < workers )) && workers=$q
  fi
fi
pkgdirs=("$ROOT"/pkgbuilds/*/)
pids=()
for (( w = 0; w < workers; w++ )); do
  (
    for (( i = w; i < ${#pkgdirs[@]}; i += workers )); do
      if ! out=$(validate_package_metadata "${pkgdirs[i]%/}" 2>&1); then
        printf '%s\n' "${out:-${pkgdirs[i]%/}: validation failed}"
      fi
    done
  ) > "$T/invalid-$w" &
  pids+=($!)
done
for p in "${pids[@]}"; do wait "$p"; done
mapfile -t invalid < <(cat "$T"/invalid-* | sed '/^$/d')
(( ${#invalid[@]} == 0 )) && pass "every package's metadata is valid" || fail "$(printf '%s; ' "${invalid[@]}")"

mkdir -p "$T/fast-rebuild/.omarchy"
echo '{"source": "local", "release_ring": "fast", "rebuild_on": ["qt6-base"]}' > "$T/fast-rebuild/.omarchy/package.json"
out=$(validate_package_metadata "$T/fast-rebuild" 2>&1) && fail "fast ring with rebuild_on accepted"
[[ $out == *"cannot be on the fast ring"* ]] && pass "fast ring with rebuild_on is refused" || fail "unexpected message: $out"

mkdir -p "$T/slow-rebuild/.omarchy"
echo '{"source": "local", "rebuild_on": ["qt6-base"]}' > "$T/slow-rebuild/.omarchy/package.json"
validate_package_metadata "$T/slow-rebuild" >/dev/null && pass "rebuild_on off the fast ring is fine" || fail "rebuild_on alone refused"

# The release ring is the only say a package has in where it publishes; a
# leftover channels list would look like a restriction and enforce nothing.
mkdir -p "$T/channels/.omarchy"
echo '{"source": "local", "channels": ["edge"]}' > "$T/channels/.omarchy/package.json"
out=$(validate_package_metadata "$T/channels" 2>&1) && fail "a channels key was accepted"
[[ $out == *"channels is gone"* ]] && pass "a channels key is refused" || fail "unexpected message: $out"

watch='"upstream": {"watch": {"git_tags": "https://example.com/x.git", "pattern": "v(?P<version>[0-9.]+)"}}'
review() { # review <name> <json>: validate a package declaring it
  mkdir -p "$T/$1/.omarchy"; echo "$2" > "$T/$1/.omarchy/package.json"
  validate_package_metadata "$T/$1" 2>&1
}
review reviewed "{\"source\": \"local\", \"review\": true, $watch}" >/dev/null &&
  pass "review with an upstream watch is fine" || fail "review with a watch refused"
review reviewed-rebuild '{"source": "local", "review": true, "rebuild_on": ["qt6-base"]}' >/dev/null &&
  pass "review with rebuild_on is fine" || fail "review with rebuild_on refused"
out=$(review review-string "{\"source\": \"local\", \"review\": \"yes\", $watch}") && fail "a string review accepted"
[[ $out == *"review"*"must be boolean"* ]] && pass "review must be boolean" || fail "unexpected message: $out"
out=$(review review-auto "{\"source\": \"local\", \"review\": true, \"auto_merge\": true, $watch}") && fail "review with auto_merge accepted"
[[ $out == *"cannot also set auto_merge"* ]] && pass "review with auto_merge is refused" || fail "unexpected message: $out"
out=$(review review-nowatch '{"source": "local", "review": true}') && fail "review without a watch accepted"
[[ $out == *"only an upstream watch"* ]] && pass "review without a watch is refused" || fail "unexpected message: $out"

# A five-minute package leaves the hourly group, which would otherwise push the
# same auto/track-branches PR from a second, concurrent run.
mkdir -p "$T/five/.omarchy"
echo "{\"source\": \"local\", \"auto_merge\": true, \"sync_cadence\": \"five-minute\", $watch}" > "$T/five/.omarchy/package.json"
package_in_lane "$T/five" five-minute && ! package_in_lane "$T/five" auto-merge &&
  pass "a five-minute package syncs only in the five-minute group" || fail "a five-minute package is in the hourly group"
out=$(review five-reviewed "{\"source\": \"local\", \"sync_cadence\": \"five-minute\", $watch}") && fail "five-minute without auto_merge accepted"
[[ $out == *"only an auto-merged package"* ]] && pass "five-minute without auto_merge is refused" || fail "unexpected message: $out"

# package_pkgbuild_var evaluates PKGBUILDs under the requested CARCH.
mkdir -p "$T/carch-branch/.omarchy"
cat > "$T/carch-branch/PKGBUILD" <<'PKG'
pkgname=t-carch
case "$CARCH" in
    x86_64) _suffix=x64 ;;
    aarch64) _suffix=arm64 ;;
    *) return 1 ;;
esac
pkgver=1.0
pkgrel=3
arch=(x86_64 aarch64)
PKG
echo '{"source":"local"}' > "$T/carch-branch/.omarchy/package.json"
[[ $(package_pkgbuild_var "$T/carch-branch" pkgver x86_64) == "1.0" ]] && pass "package_pkgbuild_var reads pkgver for x86_64" || fail "pkgver read for x86_64"
[[ $(package_pkgbuild_var "$T/carch-branch" pkgrel x86_64) == "3" ]] && pass "package_pkgbuild_var reads pkgrel for x86_64" || fail "pkgrel read for x86_64"
[[ $(package_pkgbuild_var "$T/carch-branch" _suffix aarch64) == "arm64" ]] && pass "package_pkgbuild_var follows CARCH" || fail "arch-specific value follows CARCH"
! package_pkgbuild_var "$T/carch-branch" pkgver armv7h >/dev/null 2>&1 && pass "package_pkgbuild_var reports failure on unsupported arch" || fail "package_pkgbuild_var accepted unsupported arch"

# packages_for_upstream_sync accepts an optional lane filter matching package_in_lane,
# including hook-only packages and malformed upstream declarations.
lane_root="$T/lane-filter"
for d in five-pkg auto-pkg rev-pkg hook-five bad-up plain-pkg; do
  mkdir -p "$lane_root/$d/.omarchy"
  printf "pkgname=%s\npkgver=1.0\npkgrel=1\n" "$d" > "$lane_root/$d/PKGBUILD"
done
echo "{\"source\": \"local\", \"auto_merge\": true, \"sync_cadence\": \"five-minute\", $watch}" > "$lane_root/five-pkg/.omarchy/package.json"
echo "{\"source\": \"local\", \"auto_merge\": true, $watch}" > "$lane_root/auto-pkg/.omarchy/package.json"
echo "{\"source\": \"local\", $watch}" > "$lane_root/rev-pkg/.omarchy/package.json"
echo "{\"source\": \"local\", \"auto_merge\": true, \"sync_cadence\": \"five-minute\"}" > "$lane_root/hook-five/.omarchy/package.json"
touch "$lane_root/hook-five/.omarchy/upstream.sh"
echo "{\"source\": \"local\", \"upstream\": false}" > "$lane_root/bad-up/.omarchy/package.json"
echo "{\"source\": \"local\"}" > "$lane_root/plain-pkg/.omarchy/package.json"

[[ $(PKGBUILDS_DIR="$lane_root" packages_for_upstream_sync five-minute | tr "\n" " ") == "five-pkg hook-five " ]] &&
  pass "packages_for_upstream_sync five-minute selects only five-minute packages" ||
  fail "packages_for_upstream_sync five-minute returned: $(PKGBUILDS_DIR="$lane_root" packages_for_upstream_sync five-minute | tr "\n" " ")"
[[ $(PKGBUILDS_DIR="$lane_root" packages_for_upstream_sync auto-merge | tr "\n" " ") == "auto-pkg " ]] &&
  pass "packages_for_upstream_sync auto-merge selects only hourly auto-merge packages" ||
  fail "packages_for_upstream_sync auto-merge returned: $(PKGBUILDS_DIR="$lane_root" packages_for_upstream_sync auto-merge | tr "\n" " ")"
[[ $(PKGBUILDS_DIR="$lane_root" packages_for_upstream_sync reviewed | tr "\n" " ") == "bad-up rev-pkg " ]] &&
  pass "packages_for_upstream_sync reviewed includes malformed upstream and excludes auto-merge" ||
  fail "packages_for_upstream_sync reviewed returned: $(PKGBUILDS_DIR="$lane_root" packages_for_upstream_sync reviewed | tr "\n" " ")"
[[ $(PKGBUILDS_DIR="$lane_root" packages_for_upstream_sync all | tr "\n" " ") == "auto-pkg bad-up five-pkg hook-five rev-pkg " ]] &&
  pass "packages_for_upstream_sync all selects every upstream package" ||
  fail "packages_for_upstream_sync all returned: $(PKGBUILDS_DIR="$lane_root" packages_for_upstream_sync all | tr "\n" " ")"
rc=0
out=$(PKGBUILDS_DIR="$lane_root" packages_for_upstream_sync bogus 2>&1) || rc=$?
[[ $rc -eq 2 && $out == *"invalid lane: bogus"* ]] &&
  pass "packages_for_upstream_sync rejects invalid lane" || fail "unexpected invalid lane result (rc=$rc): $out"

# rebuild_in_pr validation
review in-pr-ok '{"source": "local", "rebuild_on": ["linux-omarchy-aarch64"], "rebuild_in_pr": true}' >/dev/null &&
  pass "rebuild_in_pr with rebuild_on is fine" || fail "rebuild_in_pr with rebuild_on refused"
out=$(review in-pr-string '{"source": "local", "rebuild_on": ["linux-omarchy-aarch64"], "rebuild_in_pr": "yes"}') && fail "string rebuild_in_pr accepted"
[[ $out == *"rebuild_in_pr"*"must be boolean"* ]] && pass "rebuild_in_pr must be boolean" || fail "unexpected message: $out"
out=$(review in-pr-notriggers '{"source": "local", "rebuild_in_pr": true}') && fail "rebuild_in_pr without rebuild_on accepted"
[[ $out == *"rebuild_in_pr"*"requires rebuild_on"* ]] && pass "rebuild_in_pr requires rebuild_on" || fail "unexpected message: $out"
out=$(review in-pr-review '{"source": "local", "rebuild_on": ["linux-omarchy-aarch64"], "rebuild_in_pr": true, "review": true}') && fail "rebuild_in_pr with review accepted"
[[ $out == *"rebuild_in_pr"*"cannot also set review"* ]] && pass "rebuild_in_pr with review is refused" || fail "unexpected message: $out"

# Scoped container user-namespace allowlist
package_needs_userns aurora-flatpak-gl && pass "aurora-flatpak-gl is allowlisted for container user namespaces" ||
  fail "aurora-flatpak-gl was not allowlisted for container user namespaces"
for pkg in hyprland mesa-aurora aurora-flatpak-gl-extra ""; do
  if package_needs_userns "$pkg"; then
    fail "unexpected package allowlisted for container user namespaces: '$pkg'"
  fi
done
pass "ordinary packages are excluded from container user namespaces"
