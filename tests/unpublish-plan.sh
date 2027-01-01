#!/bin/bash
# bin/unpublish-plan retires an entry only from a channel and architecture no
# recipe publishes it to, and refuses a package a recipe still publishes
# everywhere it was asked for.
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; exit 1; }

recipe() { # recipe <name> <arches> [package.json]
  mkdir -p "$T/pkgbuilds/$1/.omarchy"
  printf 'pkgname=%s\npkgver=1\npkgrel=1\narch=(%s)\n' "$1" "$2" > "$T/pkgbuilds/$1/PKGBUILD"
  echo "${3:-"{\"source\": \"local\"}"}" > "$T/pkgbuilds/$1/.omarchy/package.json"
}
recipe everywhere "x86_64 aarch64"
recipe arm-only "aarch64"
recipe icon-theme "any"
sed -i 's/^pkgname=icon-theme$/pkgbase=icons\npkgname=(icons-light icons-dark)/' "$T/pkgbuilds/icon-theme/PKGBUILD"

plan() { OMARCHY_PKGBUILDS="$T/pkgbuilds" "$ROOT/bin/unpublish-plan" "$@" 2>"$T/err"; }
line() { grep "^$1=" <<<"$out" | cut -d= -f2-; }

out=$(plan --channels "stable" arm-only gone) || fail "arm-only refused: $(cat "$T/err")"
[[ $(line RETIRE_STABLE_X86_64) == "arm-only gone" && $(line RETIRE_STABLE_AARCH64) == gone ]] &&
  pass "a dropped architecture and a removed recipe are retired, the rest kept" || fail "arch plan: $out"
[[ -z $(line RETIRE_RC_X86_64) ]] && pass "a channel not asked for is left alone" || fail "rc touched: $out"

plan --channels "edge rc stable" everywhere >/dev/null && fail "a package published everywhere was not refused"
grep -q "still published to every channel" "$T/err" && pass "a package still published everywhere asked for is refused" || fail "message: $(cat "$T/err")"
out=$(plan --keep-live --channels "stable" everywhere arm-only gone) || fail "--keep-live refused: $(cat "$T/err")"
[[ $(line RETIRE_STABLE_X86_64) == "arm-only gone" && $(line RETIRE_STABLE_AARCH64) == gone ]] &&
  pass "--keep-live keeps a package published everywhere and plans the rest" || fail "--keep-live plan: $out"
plan --channels "edge rc stable" icons >/dev/null && fail "a pkgbase built under another directory name was retired: $(cat "$T/err")"
pass "a pkgbase is matched to the recipe that builds it, whatever its directory is called"
plan --channels "edge rc stable" icons-light >"$T/out" && fail "a live split pkgname was retired: $(cat "$T/err")"
[[ ! -s $T/out ]] && grep -q "still published to every channel" "$T/err" &&
  pass "a live split pkgname is refused with reason and no plan" || fail "live split refusal: out=$(cat "$T/out") err=$(cat "$T/err")"
out=$(plan --channels "stable" icons-retired) || fail "a retired split pkgname was refused: $(cat "$T/err")"
[[ $(line RETIRE_STABLE_X86_64) == icons-retired && $(line RETIRE_STABLE_AARCH64) == icons-retired ]] &&
  pass "a retired split pkgname is planned for retirement" || fail "retired split plan: $out"
plan --channels "edge rc stable" everywhere-debug >"$T/out" && fail "a live automatic -debug package was retired: $(cat "$T/out")"
[[ ! -s $T/out ]] && grep -q "still published to every channel" "$T/err" &&
  pass "a live automatic -debug output is refused" || fail "live debug refusal: out=$(cat "$T/out") err=$(cat "$T/err")"
recipe nodebug "x86_64 aarch64"
printf 'options=(!debug)\n' >> "$T/pkgbuilds/nodebug/PKGBUILD"
out=$(plan --channels "stable" nodebug-debug) || fail "a stale -debug package under !debug was refused: $(cat "$T/err")"
[[ $(line RETIRE_STABLE_X86_64) == nodebug-debug && $(line RETIRE_STABLE_AARCH64) == nodebug-debug ]] &&
  pass "a stale -debug output under !debug is planned for retirement" || fail "stale debug plan: $out"

# Two arch-specific recipes sharing output names (like linux-omarchy and
# linux-omarchy-aarch64) must keep both architectures protected.
recipe kernel "x86_64"
sed -i 's/^pkgname=kernel$/pkgbase=kernel\npkgname=(kernel kernel-headers)/' "$T/pkgbuilds/kernel/PKGBUILD"
recipe kernel-aarch64 "aarch64"
sed -i 's/^pkgname=kernel-aarch64$/pkgbase=kernel\npkgname=(kernel kernel-headers)/' "$T/pkgbuilds/kernel-aarch64/PKGBUILD"
for k in kernel kernel-headers; do
  plan --channels "edge rc stable" "$k" >"$T/out" && fail "shared arch-specific output $k was retired: $(cat "$T/out")"
  [[ ! -s $T/out ]] && grep -q "still published to every channel" "$T/err" &&
    pass "arch-specific recipes sharing $k protect both architectures" || fail "$k refusal: out=$(cat "$T/out") err=$(cat "$T/err")"
done
plan --channels "rc" everywhere >/dev/null && fail "a package was retired from rc although its recipe publishes it there by promotion"
pass "a package with a recipe is refused for rc too, which promotion fills from edge"
plan --channels "stable beta" gone >/dev/null && fail "an unknown channel was accepted"
pass "an unknown channel is refused"
plan --channels "stable" 'bad name' >/dev/null && fail "a bad package name was accepted"
pass "a bad package name is refused"
plan --channels >/dev/null && fail "a bare --channels was accepted"
pass "a bare --channels is refused"

refuse() { # refuse <label> <expected-stderr> <plan args...>
  local label=$1 expected=$2; shift 2
  plan "$@" >"$T/out" && fail "$label (unexpected success)"
  [[ ! -s $T/out ]] || fail "$label (unexpected stdout: $(cat -v "$T/out"))"
  cmp -s "$T/err" <(printf '%s\n' "$expected") && pass "$label" || fail "$label (stderr: $(cat -v "$T/err"))"
}
refuse "a leading-dash package name is refused" "::error::Not a package name: --remote" --channels "stable" gone --remote
refuse "whitespace-only channels are refused" '::error::usage: unpublish-plan --channels "<edge rc stable>" <pkgbase...>' --channels "   " gone
refuse "multiline channels are refused" "::error::Channels must be a single space-separated line" --channels $'stable\nedge' gone
refuse "multiline package names emit a single safe annotation" "::error::Package names must be single-line" --channels "stable" $'foo\n::warning::injected'
refuse "backslashes in channels are not unescaped" '::error::Unknown channel: sta\ble' --channels 'sta\ble' gone
mkdir -p "$T/glob-cwd" && : > "$T/glob-cwd/stable"
(cd "$T/glob-cwd" && refuse "a globbing channel name is refused without expansion" "::error::Unknown channel: st*" --channels "st*" gone)

mkdir -p "$T/decoy-path"
printf 'pkgname=decoy\npkgver=1\npkgrel=1\narch=(x86_64 aarch64)\n' > "$T/decoy-path/PKGBUILD"
PATH="$T/decoy-path:$PATH" plan --channels "edge rc stable" icons-light >"$T/out" &&
  fail "decoy PKGBUILD on PATH let a live split package be retired: $(cat "$T/out")"
[[ ! -s $T/out ]] && grep -q "still published to every channel" "$T/err" &&
  pass "unpublish-plan sources ./PKGBUILD rather than searching PATH" ||
  fail "PATH decoy test failed: out=$(cat "$T/out") err=$(cat "$T/err")"

recipe broken "x86_64 aarch64"
sed -i '1i return 1' "$T/pkgbuilds/broken/PKGBUILD"
plan --channels "stable" gone >/dev/null && fail "a plan was made although a PKGBUILD could not be read"
grep -q "Cannot read pkgbuilds/broken/PKGBUILD" "$T/err" && pass "a PKGBUILD that can't be read stops the plan" || fail "message: $(cat "$T/err")"
