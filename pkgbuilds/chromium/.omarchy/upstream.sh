#!/bin/bash
# Track Google Chrome's stable Linux version, then wait cleanly while Google's
# Chromium source builder is still publishing the matching -lite tarball and
# .hashes manifest (typically a few hours behind the deb repo). Reading the
# official .hashes file also avoids downloading the ~1 GB tarball on the sync
# runner just to compute sha256sums[0].
set -euo pipefail

PACKAGES_URL="https://dl.google.com/linux/chrome/deb/dists/stable/main/binary-amd64/Packages"
TARBALL_BASE="https://commondatastorage.googleapis.com/chromium-browser-official"
CURL_OPTS=(--http1.1 --proto "=https" --proto-redir "=https" --connect-timeout 20 --max-time 60 --retry 2)

# Read current pkgver, source[0], and sha256sums[] from PKGBUILD in a subshell
# so local patch checksums stay intact and source[0] is verified before rewrite.
recipe_json=$(
  export CARCH=x86_64
  pkgver="" source=() sha256sums=()
  # shellcheck source=/dev/null
  source ./PKGBUILD >/dev/null
  jq -n \
    --arg pkgver "${pkgver:-}" \
    --arg source0 "${source[0]:-}" \
    --argjson source_count "${#source[@]}" \
    '{pkgver: $pkgver, source0: $source0, source_count: $source_count, sha256sums: $ARGS.positional}' \
    --args "${sha256sums[@]}"
)
current=$(jq -r '.pkgver' <<<"$recipe_json")
source0=$(jq -r '.source0' <<<"$recipe_json")
source_count=$(jq -r '.source_count' <<<"$recipe_json")
mapfile -t existing_sums < <(jq -r '.sha256sums[]' <<<"$recipe_json")

if [[ -z "$current" ]] || (( ${#existing_sums[@]} != source_count )) || (( ${#existing_sums[@]} < 1 )); then
  echo "Could not read pkgver and matching sha256sums from PKGBUILD" >&2
  exit 1
fi
expected_source0="$TARBALL_BASE/chromium-${current}-lite.tar.xz"
if [[ "$source0" != "$expected_source0" ]]; then
  printf 'Unexpected source[0] in PKGBUILD: %s (expected %s)\n' "$source0" "$expected_source0" >&2
  exit 1
fi

packages=$(curl "${CURL_OPTS[@]}" -fsSL "$PACKAGES_URL")
mapfile -t raw_versions < <(awk '
  /^Package:[[:space:]]*/ { pkg = $2 }
  /^Version:[[:space:]]*/ && pkg == "google-chrome-stable" { print $2 }
  /^[[:space:]]*$/ { pkg = "" }
' <<<"$packages")

best_version=""
for raw in "${raw_versions[@]}"; do
  if [[ "$raw" =~ ^([0-9]+(\.[0-9]+)*)-[0-9]+$ ]]; then
    cand="${BASH_REMATCH[1]}"
    if [[ -z "$best_version" ]] || (( $(vercmp "$cand" "$best_version") > 0 )); then
      best_version="$cand"
    fi
  fi
done

if [[ -z "$best_version" ]]; then
  echo "No google-chrome-stable version found in $PACKAGES_URL" >&2
  exit 1
fi

if (( $(vercmp "$best_version" "$current") <= 0 )); then
  echo '{}'
  exit 0
fi

asset="chromium-${best_version}-lite.tar.xz"
tarball_url="$TARBALL_BASE/$asset"
hashes_url="$tarball_url.hashes"
hashes_file=$(mktemp)
trap 'rm -f "$hashes_file"' EXIT

hashes_code=$(curl "${CURL_OPTS[@]}" -sSL -o "$hashes_file" -w '%{http_code}' "$hashes_url")
if [[ "$hashes_code" == "404" ]]; then
  printf '%s.hashes not published yet (HTTP 404); waiting for upstream tarball\n' "$asset" >&2
  echo '{}'
  exit 0
fi
if [[ "$hashes_code" != "200" ]]; then
  printf 'Unexpected HTTP %s fetching %s\n' "$hashes_code" "$hashes_url" >&2
  exit 1
fi

tarball_code=$(curl "${CURL_OPTS[@]}" -sSLI -o /dev/null -w '%{http_code}' "$tarball_url")
if [[ "$tarball_code" == "404" ]]; then
  printf '%s not published yet (HTTP 404); waiting for upstream tarball\n' "$asset" >&2
  echo '{}'
  exit 0
fi
if [[ "$tarball_code" != "200" ]]; then
  printf 'Unexpected HTTP %s checking %s\n' "$tarball_code" "$tarball_url" >&2
  exit 1
fi

mapfile -t matched_sums < <(awk -v asset="$asset" '$1 == "sha256" && $3 == asset && NF == 3 { print $2 }' "$hashes_file")
if (( ${#matched_sums[@]} != 1 )) || [[ ! "${matched_sums[0]}" =~ ^[0-9a-f]{64}$ ]]; then
  printf 'Release %s has no unique SHA-256 checksum for %s\n' "$best_version" "$asset" >&2
  exit 1
fi

jq -n \
  --arg pkgver "$best_version" \
  --arg sum "${matched_sums[0]}" \
  '{pkgver: $pkgver, sha256sums: {any: ([$sum] + $ARGS.positional)}}' \
  --args "${existing_sums[@]:1}"
