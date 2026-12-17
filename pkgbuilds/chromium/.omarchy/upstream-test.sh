#!/bin/bash
# Offline fixtures, also run by bin/sync-upstream self-test. Needs bash, jq, and vercmp.
set -euo pipefail
hook="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/upstream.sh"
fixture_dir=$(mktemp -d)
trap 'rm -rf "$fixture_dir"' EXIT
cd "$fixture_dir"

sum_cur=$(printf 'a%.0s' {1..64})
sum_p1=$(printf 'b%.0s' {1..64})
sum_p2=$(printf 'c%.0s' {1..64})
sum_new=$(printf 'd%.0s' {1..64})

cat <<EOP > PKGBUILD
pkgname=chromium
pkgver=159.0.8154.107
pkgrel=1
source=(https://commondatastorage.googleapis.com/chromium-browser-official/chromium-\$pkgver-lite.tar.xz
        fetch-deps.py
        chromium.sh)
sha256sums=('$sum_cur' '$sum_p1' '$sum_p2')
EOP
cp PKGBUILD PKGBUILD.before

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
  local out="" write_out="" url="" is_head=0
  while (( $# > 0 )); do
    case "$1" in
      -o) out="$2"; shift 2 ;;
      -w) write_out="$2"; shift 2 ;;
      -sSLI|-I) is_head=1; shift ;;
      --proto|--proto-redir|--connect-timeout|--max-time|--retry) shift 2 ;;
      -*) shift ;;
      *) url="$1"; shift ;;
    esac
  done
  printf '%s %s\n' "$([[ "$is_head" == 1 ]] && echo HEAD || echo GET)" "$url" >> "$REQUESTS"
  case "$url" in
    https://dl.google.com/linux/chrome/deb/dists/stable/main/binary-amd64/Packages)
      printf '%s\n' "$PACKAGES_BODY"
      ;;
    https://commondatastorage.googleapis.com/chromium-browser-official/chromium-159.0.8154.112-lite.tar.xz.hashes)
      [[ "$FAIL_HASHES_CURL" != 1 ]] || return 28
      [[ -n "$out" ]] && printf '%s\n' "$HASHES_BODY" > "$out"
      [[ -n "$write_out" ]] && printf '%s' "$HASHES_CODE"
      ;;
    https://commondatastorage.googleapis.com/chromium-browser-official/chromium-159.0.8154.112-lite.tar.xz)
      [[ "$is_head" == 1 ]] || { echo "must not GET full tarball" >&2; return 99; }
      [[ -n "$write_out" ]] && printf '%s' "$TARBALL_CODE"
      ;;
    *) echo "unexpected fixture URL: $url" >&2; return 22 ;;
  esac
}
export -f curl
export PACKAGES_BODY HASHES_BODY HASHES_CODE TARBALL_CODE FAIL_HASHES_CURL
export REQUESTS="$fixture_dir/requests"
FAIL_HASHES_CURL=0

run_hook() {
  : > "$REQUESTS"
  status=0
  out=$(bash "$hook" 2>stderr) || status=$?
  check 'hook leaves the recipe untouched' yes "$(cmp -s PKGBUILD PKGBUILD.before && echo yes || echo no)"
}

echo 'Chromium release hook:'

# Already at latest deb version: only fetch Packages.
PACKAGES_BODY=$(printf 'Package: google-chrome-stable\nVersion: 159.0.8154.107-1\n\n')
HASHES_CODE=200 TARBALL_CODE=200 HASHES_BODY=""
run_hook
check 'unchanged release succeeds' 0 "$status"
check 'unchanged release emits {}' '{}' "$out"
check 'unchanged release requests only Packages' 1 "$(wc -l < "$REQUESTS" | tr -d ' ')"

# Regression: deb repo moved to .112 before Google uploaded the Chromium tarball/hashes (HTTP 404).
PACKAGES_BODY=$(printf 'Package: google-chrome-stable\nVersion: 159.0.8154.107-1\n\nPackage: google-chrome-stable\nVersion: 159.0.8154.112-1\n\n')
HASHES_CODE=404 TARBALL_CODE=404 HASHES_BODY="Not Found"
run_hook
check '404 on .hashes waits cleanly' 0 "$status"
check '404 on .hashes emits {}' '{}' "$out"
check '404 on .hashes explains wait' yes "$(grep -q 'not published yet (HTTP 404)' stderr && echo yes || echo no)"
check '404 on .hashes skips tarball HEAD' 2 "$(wc -l < "$REQUESTS" | tr -d ' ')"

# .hashes present but tarball HEAD still 404: wait cleanly.
HASHES_CODE=200 TARBALL_CODE=404
HASHES_BODY="sha256  $sum_new  chromium-159.0.8154.112-lite.tar.xz"
run_hook
check '404 on tarball HEAD waits cleanly' 0 "$status"
check '404 on tarball HEAD emits {}' '{}' "$out"
check '404 on tarball HEAD explains wait' yes "$(grep -q 'not published yet (HTTP 404)' stderr && echo yes || echo no)"

# Both .hashes and tarball HEAD 200: emit new pkgver + tarball hash + preserved local hashes.
HASHES_CODE=200 TARBALL_CODE=200
HASHES_BODY=$(printf 'md5  0123456789abcdef0123456789abcdef  chromium-159.0.8154.112-lite.tar.xz\nsha256  %s  chromium-159.0.8154.112-lite.tar.xz\n' "$sum_new")
run_hook
check 'published release succeeds' 0 "$status"
check 'new pkgver is reported' 159.0.8154.112 "$(jq -r '.pkgver // ""' <<<"$out")"
check 'tarball sha256 is updated' "$sum_new" "$(jq -r '.sha256sums.any[0] // ""' <<<"$out")"
check 'first local checksum is preserved' "$sum_p1" "$(jq -r '.sha256sums.any[1] // ""' <<<"$out")"
check 'second local checksum is preserved' "$sum_p2" "$(jq -r '.sha256sums.any[2] // ""' <<<"$out")"
check 'checksum array length is preserved' 3 "$(jq -r '.sha256sums.any | length' <<<"$out")"

# Non-404 errors (500 on .hashes, 503 on tarball, malformed .hashes, duplicate sha256, transport error) fail closed.
HASHES_CODE=500 TARBALL_CODE=200
run_hook
check '500 on .hashes fails closed' yes "$([[ "$status" != 0 ]] && echo yes || echo no)"
check '500 on .hashes emits no update' '' "$out"
check '500 on .hashes reports status' yes "$(grep -q 'Unexpected HTTP 500' stderr && echo yes || echo no)"

HASHES_CODE=200 TARBALL_CODE=503
run_hook
check '503 on tarball HEAD fails closed' yes "$([[ "$status" != 0 ]] && echo yes || echo no)"
check '503 on tarball HEAD emits no update' '' "$out"
check '503 on tarball HEAD reports status' yes "$(grep -q 'Unexpected HTTP 503' stderr && echo yes || echo no)"

TARBALL_CODE=200
HASHES_BODY="sha256  not-a-hash  chromium-159.0.8154.112-lite.tar.xz"
run_hook
check 'invalid sha256 in .hashes fails closed' yes "$([[ "$status" != 0 ]] && echo yes || echo no)"
check 'invalid sha256 emits no update' '' "$out"
check 'invalid sha256 explains failure' yes "$(grep -q 'no unique SHA-256 checksum' stderr && echo yes || echo no)"

HASHES_BODY=$(printf 'sha256  %s  chromium-159.0.8154.112-lite.tar.xz\nsha256  %s  chromium-159.0.8154.112-lite.tar.xz\n' "$sum_new" "$sum_new")
run_hook
check 'duplicate sha256 in .hashes fails closed' yes "$([[ "$status" != 0 ]] && echo yes || echo no)"
check 'duplicate sha256 emits no update' '' "$out"
check 'duplicate sha256 explains failure' yes "$(grep -q 'no unique SHA-256 checksum' stderr && echo yes || echo no)"

HASHES_BODY="sha256  $sum_new  chromium-159.0.8154.112-lite.tar.xz"
FAIL_HASHES_CURL=1
run_hook
check 'curl transport failure fails closed' 28 "$status"
check 'curl transport failure emits no update' '' "$out"
FAIL_HASHES_CURL=0

[[ "$failures" == 0 ]]
