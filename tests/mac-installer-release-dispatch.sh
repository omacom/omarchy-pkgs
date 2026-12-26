#!/bin/bash
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$REPO_ROOT/bin/mac-installer-release-dispatch"

WORKDIR=$(mktemp -d)
trap 'rm -rf "$WORKDIR"' EXIT

PASS=0
FAIL=0
pass() { echo "PASS: $1"; PASS=$((PASS + 1)); }
fail() { echo "FAIL: $1"; FAIL=$((FAIL + 1)); }

make_db() {
  local out=$1 tree=$WORKDIR/db-tree-$RANDOM
  shift
  mkdir -p "$tree"
  while [[ $# -ge 2 ]]; do
    local name=$1 ver=$2
    mkdir -p "$tree/$name-$ver"
    printf '%%FILENAME%%\n%s-%s-aarch64.pkg.tar.zst\n\n%%NAME%%\n%s\n\n%%VERSION%%\n%s\n\n' \
      "$name" "$ver" "$name" "$ver" >"$tree/$name-$ver/desc"
    shift 2
  done
  tar -czf "$out" -C "$tree" .
  rm -rf "$tree"
}

STUB_BIN="$WORKDIR/bin"
mkdir -p "$STUB_BIN"
cat > "$STUB_BIN/curl" <<'STUB'
#!/bin/bash
set -euo pipefail
args=("$@")
url="${args[${#args[@]}-1]}"
printf '%s\n' "${args[*]}" >> "$STUB_LOG/curl-calls.txt"
if [[ " ${args[*]} " == *"/omarchy.db"* ]]; then
  out=""
  for ((i = 0; i < ${#args[@]}; i++)); do
    if [[ ${args[i]} == "-o" ]]; then
      out="${args[i+1]}"
    fi
  done
  [[ ${STUB_DB_FAIL:-0} == 0 ]] || exit 22
  if [[ -n $out ]]; then
    cp "$STUB_DB_FILE" "$out"
  else
    cat "$STUB_DB_FILE"
  fi
  exit 0
fi
cat > "$STUB_LOG/curl-stdin.txt"
for ((i = 0; i < ${#args[@]}; i++)); do
  if [[ ${args[i]} == "--data" ]]; then
    printf '%s' "${args[i+1]}" > "$STUB_LOG/curl-body.json"
  fi
done
printf '%s' "${STUB_HTTP_STATUS:-204}"
STUB
chmod +x "$STUB_BIN/curl"

STUB_LOG="$WORKDIR/log"
mkdir -p "$STUB_LOG"
reset_log() { rm -rf "$STUB_LOG"; mkdir -p "$STUB_LOG"; }

run_script() {
  PATH="$STUB_BIN:$PATH" STUB_LOG="$STUB_LOG" \
    GITHUB_REPOSITORY="omacom/omarchy-pkgs" \
    GITHUB_SHA="1111111111111111111111111111111111111111" \
    GITHUB_RUN_ID="99999" \
    GITHUB_SERVER_URL="https://github.com" \
    "$SCRIPT" "$@"
}

# 1. release-rc live publish of v4.6.0-rc2 matching live rc DB
DB_RC2="$WORKDIR/rc2.db"
make_db "$DB_RC2" omarchy 4.6.0rc2-1 omarchy-settings 4.6.0rc2-1
DB_RC2_SHA=$(sha256sum "$DB_RC2" | cut -d' ' -f1)

cat > "$WORKDIR/rc2.json" <<'JSON'
{
  "kind": "release-rc",
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "rc", "arch": "x86_64", "status": "published", "packages": ["omarchy-4.6.0rc2-1-x86_64", "omarchy-settings-4.6.0rc2-1-x86_64"]},
    {"mirror": "rc", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.0rc2-1-aarch64", "omarchy-settings-4.6.0rc2-1-aarch64"]},
    {"mirror": "edge", "arch": "aarch64", "status": "published", "packages": ["omarchy-dev-4.6.0rc2-1-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_RC2" run_script --dry-run "$WORKDIR/rc2.json")
if [[ $(jq -r '[.schema, .channel, .arch, .release_tag, .final_tag_on_rc, .omarchy_version, .omarchy_settings_version] | join("|")' <<<"$out") == "1|rc|aarch64|v4.6.0-rc2|false|4.6.0rc2-1|4.6.0rc2-1" ]]; then
  pass "release-rc sends vX.Y.Z-rcN with final_tag_on_rc=false"
else
  fail "unexpected rc2 payload: $out"
fi
if [[ $(jq -r '.database_sha256' <<<"$out") == "$DB_RC2_SHA" ]]; then
  pass "the rc database sha256 is included"
else
  fail "expected database_sha256 $DB_RC2_SHA, got $(jq -r '.database_sha256' <<<"$out")"
fi
if grep -q "Cache-Control: no-cache" "$STUB_LOG/curl-calls.txt" && grep -q "https://pkgs.omarchy.org/rc/aarch64/omarchy.db?" "$STUB_LOG/curl-calls.txt" && grep -q -- "--retry 2 --retry-delay 2 --retry-max-time 30" "$STUB_LOG/curl-calls.txt"; then
  pass "the rc database is read past the CDN cache with bounded retries"
else
  fail "expected cache-busted rc DB fetch with bounded retries"
fi
if [[ ! -f "$STUB_LOG/curl-body.json" ]]; then
  pass "dry run posts nothing"
else
  fail "dry run posted"
fi

# 2. Delayed/rerun RC1 record against live RC2 DB must NOT dispatch
cat > "$WORKDIR/stale-rc1.json" <<'JSON'
{
  "kind": "release-rc",
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "rc", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.0rc1-1-aarch64", "omarchy-settings-4.6.0rc1-1-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_RC2" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/stale-rc1.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"skipping stale dispatch"* ]]; then
  pass "delayed RC1 record against live RC2 DB skips stale dispatch"
else
  fail "delayed RC1 record should skip: $out"
fi

# 3. release-rc live publish of final tag v4.6.0 on rc sets final_tag_on_rc=true
DB_RC_FINAL="$WORKDIR/rc-final.db"
make_db "$DB_RC_FINAL" omarchy 4.6.0-1 omarchy-settings 4.6.0-1
cat > "$WORKDIR/rc-final.json" <<'JSON'
{
  "kind": "release-rc",
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "rc", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.0-1-aarch64", "omarchy-settings-4.6.0-1-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_RC_FINAL" run_script --dry-run "$WORKDIR/rc-final.json")
if [[ $(jq -r '[.channel, .release_tag, .final_tag_on_rc] | join("|")' <<<"$out") == "rc|v4.6.0|true" ]]; then
  pass "a final tag on rc sets final_tag_on_rc=true"
else
  fail "unexpected final-on-rc payload: $out"
fi

# 4. promote rc -> stable live publish of v4.6.0 sends POST with token on stdin and bounded retry
DB_STABLE="$WORKDIR/stable.db"
make_db "$DB_STABLE" omarchy 4.6.0-1 omarchy-settings 4.6.0-1
cat > "$WORKDIR/promote-stable.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "x86_64", "status": "published", "packages": ["omarchy-4.6.0-1-x86_64", "omarchy-settings-4.6.0-1-x86_64"]},
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.0-1-aarch64", "omarchy-settings-4.6.0-1-aarch64", "linux-aurora-7.3.0.aurora2-2-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_STABLE" MAC_INSTALLER_DISPATCH_TOKEN=secret-token run_script "$WORKDIR/promote-stable.json")
if [[ $out == *"Notified omacom/omarchy-mac-installer (release-mac-published): stable v4.6.0"* ]]; then
  pass "promote rc->stable dispatches stable v4.6.0"
else
  fail "unexpected promote-stable output: $out"
fi
if [[ $(jq -r '[.event_type, .client_payload.channel, .client_payload.release_tag, .client_payload.final_tag_on_rc] | join("|")' "$STUB_LOG/curl-body.json") == "release-mac-published|stable|v4.6.0|false" ]]; then
  pass "stable dispatch carries release-mac-published and final_tag_on_rc=false"
else
  fail "unexpected POST body: $(cat "$STUB_LOG/curl-body.json")"
fi
if grep -q 'Authorization: Bearer secret-token' "$STUB_LOG/curl-stdin.txt" && ! grep -q 'secret-token' "$STUB_LOG/curl-calls.txt"; then
  pass "token reaches curl on stdin only"
else
  fail "token handling failed"
fi
if grep -q -- '--retry-max-time 60' "$STUB_LOG/curl-calls.txt"; then
  pass "POST retry time is bounded with --retry-max-time 60"
else
  fail "expected --retry-max-time 60 on curl POST"
fi
if grep -q "https://pkgs.omarchy.org/stable/aarch64/omarchy.db?" "$STUB_LOG/curl-calls.txt"; then
  pass "stable database URL is fetched for stable promotion"
else
  fail "expected stable DB fetch"
fi

# 5. Partial promote rc -> stable completing a pair dispatches when live DB has matching pair
cat > "$WORKDIR/promote-partial.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-settings-4.6.0-1-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_STABLE" run_script --dry-run "$WORKDIR/promote-partial.json")
if [[ $(jq -r '[.channel, .release_tag, .omarchy_version, .omarchy_settings_version] | join("|")' <<<"$out") == "stable|v4.6.0|4.6.0-1|4.6.0-1" ]]; then
  pass "partial stable promotion completing a matching live pair dispatches"
else
  fail "partial promotion should dispatch when live DB matches: $out"
fi

# 6. Partial promote when live DB is still mismatched sends nothing
DB_MISMATCH="$WORKDIR/mismatch.db"
make_db "$DB_MISMATCH" omarchy 4.5.0-1 omarchy-settings 4.6.0-1
reset_log
out=$(STUB_DB_FILE="$DB_MISMATCH" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/promote-partial.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"does not serve a matching pair"* ]]; then
  pass "partial promotion with mismatched live DB sends nothing"
else
  fail "mismatched live DB should send nothing: $out"
fi

# 7. promote edge -> rc sends nothing (only release-rc dispatches rc)
cat > "$WORKDIR/promote-edge-rc.json" <<'JSON'
{
  "kind": "promote",
  "from": "edge",
  "to": "rc",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "rc", "arch": "aarch64", "status": "published", "packages": ["linux-aurora-7.3.0.aurora2-2-aarch64"]}
  ]
}
JSON

reset_log
STUB_DB_FILE="$DB_RC2" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/promote-edge-rc.json" >/dev/null
if [[ ! -f "$STUB_LOG/curl-body.json" ]]; then
  pass "promote edge->rc never dispatches a release build"
else
  fail "promote edge->rc dispatched unexpectedly"
fi

# 8. promote rc -> stable without omarchy pair sends nothing
cat > "$WORKDIR/promote-stable-other.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["linux-aurora-7.3.0.aurora2-2-aarch64"]}
  ]
}
JSON

reset_log
STUB_DB_FILE="$DB_STABLE" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/promote-stable-other.json" >/dev/null
if [[ ! -f "$STUB_LOG/curl-body.json" ]]; then
  pass "promote rc->stable without omarchy pair sends nothing"
else
  fail "promote without omarchy pair dispatched unexpectedly"
fi

# 9. promote dry_run=true record sends nothing
jq '.dry_run = true' "$WORKDIR/promote-stable.json" > "$WORKDIR/promote-dry.json"
reset_log
STUB_DB_FILE="$DB_STABLE" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/promote-dry.json" >/dev/null
if [[ ! -f "$STUB_LOG/curl-body.json" ]]; then
  pass "dry_run promote record sends nothing"
else
  fail "dry_run promote dispatched unexpectedly"
fi

# 10. Pre-release version promoted to stable is refused
DB_STABLE_RC="$WORKDIR/stable-rc.db"
make_db "$DB_STABLE_RC" omarchy 4.6.0rc2-1 omarchy-settings 4.6.0rc2-1
cat > "$WORKDIR/promote-stable-rc.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.0rc2-1-aarch64", "omarchy-settings-4.6.0rc2-1-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_STABLE_RC" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/promote-stable-rc.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"refusing pre-release version"* ]]; then
  pass "pre-release version on stable is refused"
else
  fail "pre-release version on stable was not refused: $out"
fi

# 11. Mismatched omarchy / omarchy-settings in record sends nothing
cat > "$WORKDIR/mismatch-rec.json" <<'JSON'
{
  "kind": "release-rc",
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "rc", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.0rc2-1-aarch64", "omarchy-settings-4.6.0rc1-1-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_RC2" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/mismatch-rec.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"mismatched release pair"* ]]; then
  pass "mismatched omarchy/omarchy-settings versions in record send nothing"
else
  fail "mismatched pair in record was not rejected: $out"
fi

# 12. Proof prefix (including literal OMARCHY_PUBLISH_PREFIX=live) sends nothing
jq '.target = "proof/test"' "$WORKDIR/rc2.json" > "$WORKDIR/proof.json"
reset_log
STUB_DB_FILE="$DB_RC2" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/proof.json" >/dev/null
if [[ ! -f "$STUB_LOG/curl-body.json" ]]; then
  pass "proof target sends nothing"
else
  fail "proof target dispatched"
fi

reset_log
out=$(OMARCHY_PUBLISH_PREFIX="live" STUB_DB_FILE="$DB_RC2" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/rc2.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"OMARCHY_PUBLISH_PREFIX is set"* ]]; then
  pass "OMARCHY_PUBLISH_PREFIX=live sends nothing even when target==live"
else
  fail "OMARCHY_PUBLISH_PREFIX=live dispatched: $out"
fi

# 13. Malformed slot missing packages warns/skips cleanly with exit 0
cat > "$WORKDIR/malformed-slot.json" <<'JSON'
{
  "kind": "release-rc",
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "rc", "arch": "aarch64", "status": "published"}
  ]
}
JSON

reset_log
if out=$(STUB_DB_FILE="$DB_RC2" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/malformed-slot.json") && [[ ! -f "$STUB_LOG/curl-body.json" ]]; then
  pass "slot missing packages exits 0 without dispatching"
else
  fail "slot missing packages failed: $out"
fi

cat > "$WORKDIR/bad-packages-type.json" <<'JSON'
{
  "kind": "release-rc",
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "rc", "arch": "aarch64", "status": "published", "packages": "not-an-array"}
  ]
}
JSON

reset_log
if out=$(STUB_DB_FILE="$DB_RC2" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/bad-packages-type.json") && [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"not a publish record"* ]]; then
  pass "slot with non-array packages warns and exits 0"
else
  fail "non-array packages failed: $out"
fi

# 14. Unreadable DB warns and exits 0 without dispatching
reset_log
if out=$(STUB_DB_FAIL=1 STUB_DB_FILE="$DB_RC2" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/rc2.json") && [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"::warning"* ]]; then
  pass "unreadable DB warns and exits 0 without dispatching"
else
  fail "unreadable DB handling failed: $out"
fi

# 15. Missing token skips with notice and exits 0
reset_log
out=$(STUB_DB_FILE="$DB_RC2" MAC_INSTALLER_DISPATCH_TOKEN="" run_script "$WORKDIR/rc2.json")
if [[ $out == *"::notice"* && ! -f "$STUB_LOG/curl-body.json" ]]; then
  pass "missing token skips with notice and exits 0"
else
  fail "missing token handling failed: $out"
fi

# 16. HTTP error warns with actionable fallback flags (including final-tag-on-rc=true) and exits 0
reset_log
out=$(STUB_DB_FILE="$DB_RC_FINAL" STUB_HTTP_STATUS=403 MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/rc-final.json")
if [[ $out == *"::warning"* && $out == *"HTTP 403"* && $out == *"-f dry-run=false -f release-tag=v4.6.0 -f final-tag-on-rc=true"* ]]; then
  pass "HTTP error on final-on-rc warns with exact manual flags and exits 0"
else
  fail "HTTP error warning missing manual flags: $out"
fi

# 17. Matching [epoch:]pkgver with independent pkgrel bumps dispatches cleanly
DB_SPLIT="$WORKDIR/stable-split.db"
make_db "$DB_SPLIT" omarchy 4.6.1-1 omarchy-settings 4.6.1-3
cat > "$WORKDIR/promote-split-both.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.1-1-aarch64", "omarchy-settings-4.6.1-3-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_SPLIT" run_script --dry-run "$WORKDIR/promote-split-both.json")
if [[ $(jq -r '[.channel, .release_tag, .omarchy_version, .omarchy_settings_version] | join("|")' <<<"$out") == "stable|v4.6.1|4.6.1-1|4.6.1-3" ]]; then
  pass "split pkgrel pair in record and live DB dispatches with exact versions"
else
  fail "split pkgrel pair should dispatch: $out"
fi

# Settings-only pkgrel promotion to stable where omarchy 4.6.1-1 is already live
cat > "$WORKDIR/promote-settings-only.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-settings-4.6.1-3-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_SPLIT" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/promote-settings-only.json")
if [[ $out == *"omarchy 4.6.1-1, omarchy-settings 4.6.1-3"* && $(jq -r '[.client_payload.omarchy_version, .client_payload.omarchy_settings_version] | join("|")' "$STUB_LOG/curl-body.json") == "4.6.1-1|4.6.1-3" ]]; then
  pass "settings-only pkgrel promotion dispatches when [epoch:]pkgver matches"
else
  fail "settings-only pkgrel promotion should dispatch: $out"
fi

# Stale settings-only pkgrel record against newer live settings pkgrel still skips
jq '.slots[0].packages = ["omarchy-settings-4.6.1-2-aarch64"]' "$WORKDIR/promote-settings-only.json" > "$WORKDIR/promote-settings-stale.json"
reset_log
out=$(STUB_DB_FILE="$DB_SPLIT" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/promote-settings-stale.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"skipping stale dispatch"* ]]; then
  pass "stale settings pkgrel record skips dispatch"
else
  fail "stale settings pkgrel record should skip: $out"
fi

# Matching nonzero epoch with split pkgrel dispatches cleanly
DB_EPOCH="$WORKDIR/stable-epoch.db"
make_db "$DB_EPOCH" omarchy 1:4.6.1-1 omarchy-settings 1:4.6.1-3
cat > "$WORKDIR/promote-epoch.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-1:4.6.1-1-aarch64", "omarchy-settings-1:4.6.1-3-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_EPOCH" run_script --dry-run "$WORKDIR/promote-epoch.json")
if [[ $(jq -r '[.release_tag, .omarchy_version, .omarchy_settings_version] | join("|")' <<<"$out") == "v4.6.1|1:4.6.1-1|1:4.6.1-3" ]]; then
  pass "matching nonzero epoch with split pkgrel dispatches cleanly"
else
  fail "matching nonzero epoch should dispatch: $out"
fi

# Mismatched epoch in record or live DB is refused
cat > "$WORKDIR/mismatch-epoch-rec.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-1:4.6.1-1-aarch64", "omarchy-settings-4.6.1-3-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_SPLIT" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/mismatch-epoch-rec.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"mismatched release pair"* ]]; then
  pass "mismatched epoch in record is refused"
else
  fail "mismatched epoch in record was not refused: $out"
fi

DB_EPOCH_MISMATCH="$WORKDIR/stable-epoch-mismatch.db"
make_db "$DB_EPOCH_MISMATCH" omarchy 1:4.6.1-1 omarchy-settings 4.6.1-3
reset_log
out=$(STUB_DB_FILE="$DB_EPOCH_MISMATCH" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/promote-settings-only.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"does not serve a matching pair"* ]]; then
  pass "mismatched epoch in live DB is refused"
else
  fail "mismatched epoch in live DB was not refused: $out"
fi

# Malformed pkgrel or missing pkgrel alongside a valid sibling in record is refused
cat > "$WORKDIR/bad-pkgrel-rec.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.1-bogus-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_SPLIT" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/bad-pkgrel-rec.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"invalid package entry"* ]]; then
  pass "malformed pkgrel in record is refused"
else
  fail "malformed pkgrel in record was not refused: $out"
fi

cat > "$WORKDIR/missing-pkgrel-sibling.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.1-aarch64", "omarchy-settings-4.6.1-3-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_SPLIT" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/missing-pkgrel-sibling.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"invalid package entry"* ]]; then
  pass "missing pkgrel alongside valid sibling is refused instead of partial dispatch"
else
  fail "missing pkgrel alongside valid sibling should not dispatch: $out"
fi

for bad_case in \
  'empty-entry|["", "omarchy-settings-4.6.1-3-aarch64"]' \
  'null-entry|[null, "omarchy-settings-4.6.1-3-aarch64"]' \
  'bad-arch|["omarchy-4.6.1-1-x86_64", "omarchy-settings-4.6.1-3-aarch64"]'; do
  label=${bad_case%%|*}
  pkgs=${bad_case#*|}
  jq --argjson pkgs "$pkgs" '.slots[0].packages = $pkgs' "$WORKDIR/promote-settings-only.json" > "$WORKDIR/$label.json"
  reset_log
  out=$(STUB_DB_FILE="$DB_SPLIT" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/$label.json")
  if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"invalid package entry"* ]]; then
    pass "malformed record entry ($label) is refused"
  else
    fail "malformed record entry ($label) should not dispatch: $out"
  fi
done

cat > "$WORKDIR/duplicate-sibling.json" <<'JSON'
{
  "kind": "promote",
  "from": "rc",
  "to": "stable",
  "dry_run": false,
  "target": "live",
  "result": "success",
  "slots": [
    {"mirror": "stable", "arch": "aarch64", "status": "published", "packages": ["omarchy-4.6.1-1-aarch64", "omarchy-4.6.1-2-aarch64", "omarchy-settings-4.6.1-3-aarch64"]}
  ]
}
JSON

reset_log
out=$(STUB_DB_FILE="$DB_SPLIT" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/duplicate-sibling.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"duplicate omarchy release entry"* ]]; then
  pass "duplicate omarchy release entry in record is refused"
else
  fail "duplicate omarchy release entry should not dispatch: $out"
fi

DB_BAD_PKGREL="$WORKDIR/stable-bad-pkgrel.db"
make_db "$DB_BAD_PKGREL" omarchy 4.6.1-bogus omarchy-settings 4.6.1-3
reset_log
out=$(STUB_DB_FILE="$DB_BAD_PKGREL" MAC_INSTALLER_DISPATCH_TOKEN=secret run_script "$WORKDIR/promote-settings-only.json")
if [[ ! -f "$STUB_LOG/curl-body.json" && $out == *"does not serve a matching pair"* ]]; then
  pass "malformed pkgrel in live DB is refused"
else
  fail "malformed pkgrel in live DB was not refused: $out"
fi

echo ""
echo "Passed: $PASS  Failed: $FAIL"
(( FAIL == 0 ))
