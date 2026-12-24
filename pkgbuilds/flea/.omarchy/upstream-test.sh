#!/bin/bash
# Offline fixtures, also run by bin/sync-upstream self-test. Needs bash, jq, tar, and vercmp.
set -euo pipefail
hook="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/upstream.sh"
fixture_dir=$(mktemp -d)
trap 'rm -rf "$fixture_dir"' EXIT
cd "$fixture_dir"
printf 'pkgver=0.4.3\npkgrel=1\n' > PKGBUILD
cp PKGBUILD PKGBUILD.before

# Build two real tarballs: one with the expected root and one with a mismatched root.
mkdir -p "$fixture_dir/good-src/flea-0.5.1" "$fixture_dir/bad-src/wrong-root"
printf 'ok\n' > "$fixture_dir/good-src/flea-0.5.1/README"
printf 'ok\n' > "$fixture_dir/bad-src/wrong-root/README"
tar -czf "$fixture_dir/good.tar.gz" -C "$fixture_dir/good-src" flea-0.5.1
tar -czf "$fixture_dir/bad.tar.gz" -C "$fixture_dir/bad-src" wrong-root
GOOD_SUM=$(sha256sum "$fixture_dir/good.tar.gz" | cut -d' ' -f1)
BAD_SUM=$(sha256sum "$fixture_dir/bad.tar.gz" | cut -d' ' -f1)

failures=0
check() {
  if [[ "$2" == "$3" ]]; then
    echo "  ok: $1"
  else
    echo "  FAIL: $1 (expected '$2', got '$3')"
    failures=$((failures + 1))
  fi
}

curl() {
  local out="" url=""
  while (( $# > 0 )); do
    case "$1" in
      -o) out="$2"; shift 2 ;;
      -*) shift ;;
      *) url="$1"; shift ;;
    esac
  done
  printf '%s\n' "$url" >> "$REQUESTS"
  case "$url" in
    https://api.github.com/repos/thisisgm/flea/releases?per_page=100)
      printf '%s' "$RELEASES"
      ;;
    https://github.com/thisisgm/flea/releases/download/v0.5.1/SHASUMS256.txt)
      printf '%s\n' "$CHECKSUMS"
      ;;
    https://github.com/thisisgm/flea/releases/download/v0.5.1/flea-v0.5.1.tar.gz)
      cp "$TARBALL" "$out"
      ;;
    *) echo "unexpected fixture URL: $url" >&2; return 22 ;;
  esac
}
export -f curl
export RELEASES CHECKSUMS TARBALL REQUESTS="$fixture_dir/requests" MIN_RELEASE_AGE_SECONDS=0 BYPASS_MIN_RELEASE_AGE=""

run_hook() {
  : > "$REQUESTS"
  status=0
  out=$(bash "$hook" 2>stderr) || status=$?
  check 'hook leaves the recipe untouched' yes "$(cmp -s PKGBUILD PKGBUILD.before && echo yes || echo no)"
}

echo 'Flea release hook:'

# Regression: upstream added a rolling non-semver "update-feed" release tag
# alongside normal vX.Y.Z releases. Skip it and still pick v0.5.1.
RELEASES='[
  {"tag_name":"update-feed","draft":false,"prerelease":false,"published_at":"2026-12-17T15:27:50Z"},
  {"tag_name":"v0.5.1","draft":false,"prerelease":false,"published_at":"2026-12-17T00:17:24Z"},
  {"tag_name":"v0.4.3","draft":false,"prerelease":false,"published_at":"2026-11-14T07:17:11Z"}
]'
CHECKSUMS="$GOOD_SUM  flea-v0.5.1.tar.gz"
TARBALL="$fixture_dir/good.tar.gz"
run_hook
check 'non-semver release tag alongside newer semver succeeds' 0 "$status"
check 'newer semver version is reported' 0.5.1 "$(jq -r '.pkgver // ""' <<<"$out")"
check 'verified tarball checksum is reported' "$GOOD_SUM" "$(jq -r '.sha256sums.any[0] // ""' <<<"$out")"

# Non-semver tag alongside only the current version returns {} without fetching assets.
RELEASES='[
  {"tag_name":"update-feed","draft":false,"prerelease":false,"published_at":"2026-12-17T15:27:50Z"},
  {"tag_name":"v0.4.3","draft":false,"prerelease":false,"published_at":"2026-11-14T07:17:11Z"}
]'
run_hook
check 'non-semver tag with no newer version succeeds' 0 "$status"
check 'no update emitted when already current' '{}' "$out"
check 'unchanged check only calls the releases API' 1 "$(wc -l < "$REQUESTS" | tr -d ' ')"

# If zero valid semver releases exist, fail closed instead of silently skipping.
RELEASES='[
  {"tag_name":"update-feed","draft":false,"prerelease":false,"published_at":"2026-12-17T15:27:50Z"}
]'
run_hook
check 'zero semver releases fails closed' yes "$([[ "$status" != 0 ]] && echo yes || echo no)"
check 'zero semver releases emits no update' '' "$out"
check 'zero semver releases explains failure' yes "$(grep -q 'No stable releases found' stderr && echo yes || echo no)"

# Checksum mismatch fails closed.
RELEASES='[{"tag_name":"v0.5.1","draft":false,"prerelease":false,"published_at":"2026-12-17T00:17:24Z"}]'
CHECKSUMS="$(printf '0%.0s' {1..64})  flea-v0.5.1.tar.gz"
TARBALL="$fixture_dir/good.tar.gz"
run_hook
check 'checksum mismatch fails closed' yes "$([[ "$status" != 0 ]] && echo yes || echo no)"
check 'checksum mismatch emits no update' '' "$out"
check 'checksum mismatch explains failure' yes "$(grep -q 'does not match its checksum manifest' stderr && echo yes || echo no)"

# Mismatched tarball root fails closed.
CHECKSUMS="$BAD_SUM  flea-v0.5.1.tar.gz"
TARBALL="$fixture_dir/bad.tar.gz"
run_hook
check 'wrong tarball root fails closed' yes "$([[ "$status" != 0 ]] && echo yes || echo no)"
check 'wrong tarball root emits no update' '' "$out"
check 'wrong tarball root explains failure' yes "$(grep -q 'contains root wrong-root' stderr && echo yes || echo no)"

[[ "$failures" == 0 ]]
