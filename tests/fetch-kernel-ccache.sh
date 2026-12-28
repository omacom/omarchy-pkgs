#!/bin/bash
# Self-test for bin/fetch-kernel-ccache: a PR build takes the newest cache this
# repository's master made, never one a pull request uploaded under the same
# name, and compiles from scratch when there is none it can use.
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")/.."
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
pass() { printf 'PASS: %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

# Answers the listing from $T/artifacts.json and a download from $T/<its last part>.
mkdir -p "$T/bin"
cat > "$T/bin/curl" <<'SH'
#!/bin/bash
out="" url=""
while (( $# )); do
  case "$1" in
    -o) out=$2; shift 2 ;;
    https://*) url=$1; shift ;;
    *) shift ;;
  esac
done
echo "$url" >> "$FAKE/calls"
if [[ $url == *"/actions/artifacts?name="* ]]; then cat "$FAKE/artifacts.json"; else cp "$FAKE/${url##*/}" "$out"; fi
SH
cat > "$T/bin/unzip" <<'SH'
#!/usr/bin/env python3
import sys, zipfile
sys.stdout.buffer.write(zipfile.ZipFile(sys.argv[2]).read(sys.argv[3]))
SH
chmod +x "$T/bin/curl" "$T/bin/unzip"

pack() { # <zip name> <content>
  rm -rf "$T/store" && mkdir -p "$T/store/a" && echo "$2" > "$T/store/a/object"
  tar -cf "$T/ccache.tar" -C "$T/store" .
  python3 -c 'import sys, zipfile; zipfile.ZipFile(sys.argv[1], "w").write(sys.argv[2], "ccache.tar")' "$T/$1" "$T/ccache.tar"
}
artifact() { # <zip name> <created> <branch> <head repository id> [expired]
  jq -cn --arg u "https://api.github.com/x/$1" --arg c "$2" --arg b "$3" --argjson r "$4" --argjson e "${5:-false}" \
    '{name: "kernel-ccache-linux-x-aarch64", archive_download_url: $u, created_at: $c, expired: $e,
      workflow_run: {head_branch: $b, repository_id: 1, head_repository_id: $r}}'
}
fetch() {
  rm -rf "$T/out" "$T/calls"
  PATH="$T/bin:$PATH" FAKE="$T" GH_TOKEN=t GITHUB_REPOSITORY=o/r bin/fetch-kernel-ccache linux-x aarch64 "$T/out" > "$T/log" 2>&1 ||
    { rc=$?; cat "$T/log"; fail "$1: exited $rc"; }
  [[ ! -e "$T/out.zip" ]] || fail "$1: left the download behind"
}

pack old.zip old; pack new.zip new; pack pr.zip pr
{ artifact old.zip 2026-01-01T00:00:00Z master 1; artifact new.zip 2026-01-02T00:00:00Z master 1
  artifact pr.zip 2026-01-03T00:00:00Z feature 1; artifact pr.zip 2026-01-04T00:00:00Z master 2
  artifact pr.zip 2026-01-05T00:00:00Z master 1 true; } | jq -s '{artifacts: .}' > "$T/artifacts.json"
fetch "newest from master"
[[ "$(cat "$T/out/a/object")" == new ]] || fail "took $(cat "$T/out/a/object"), not master's newest cache"
pass "takes the newest cache master made, not a pull request's, a fork's master or an expired one"

artifact pr.zip 2026-01-04T00:00:00Z master 2 | jq -s '{artifacts: .}' > "$T/artifacts.json"
fetch "none from master"
[[ ! -e "$T/out" ]] && ! grep -q pr.zip "$T/calls" || fail "used a fork's cache"
pass "compiles from scratch when only a fork uploaded one"

echo "not a zip" > "$T/broken.zip"
artifact broken.zip 2026-01-04T00:00:00Z master 1 | jq -s '{artifacts: .}' > "$T/artifacts.json"
fetch "broken download"
[[ ! -e "$T/out" ]] || fail "kept a cache it could not unpack"
echo "not json" > "$T/artifacts.json"
fetch "listing fails"
[[ ! -e "$T/out" ]] || fail "made a cache out of nothing"
pass "compiles from scratch when the cache cannot be listed or unpacked"
