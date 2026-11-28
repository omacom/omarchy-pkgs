#!/bin/bash
# bin/unpublish-plan retires an entry only from a channel and architecture no
# recipe publishes it to, and refuses a package a recipe still publishes
# everywhere it was asked for.
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; exit 1; }

recipe() { # recipe <dir> <arches> [package.json] [pkgbase]
  mkdir -p "$T/pkgbuilds/$1/.omarchy"
  printf '%spkgname=%s\npkgver=1\npkgrel=1\narch=(%s)\n' "${4:+pkgbase=$4$'\n'}" "$1" "$2" > "$T/pkgbuilds/$1/PKGBUILD"
  echo "${3:-"{\"source\": \"local\"}"}" > "$T/pkgbuilds/$1/.omarchy/package.json"
}
recipe everywhere "x86_64 aarch64"
recipe arm-only "aarch64"
recipe icon-theme "any"
sed -i 's/^pkgname=icon-theme$/pkgbase=icons\npkgname=(icons-light icons-dark)/' "$T/pkgbuilds/icon-theme/PKGBUILD"

plan() { CI_ARCHES="x86_64 aarch64" OMARCHY_PKGBUILDS="$T/pkgbuilds" "$ROOT/bin/unpublish-plan" "$@" 2>"$T/err"; }
line() { grep "^$1=" <<<"$out" | cut -d= -f2-; }

out=$(plan --channels "stable" arm-only gone) || fail "arm-only refused: $(cat "$T/err")"
[[ $(line RETIRE_STABLE_X86_64) == "arm-only gone" && $(line RETIRE_STABLE_AARCH64) == gone ]] &&
  pass "a dropped architecture and a removed recipe are retired, the rest kept" || fail "arch plan: $out"
[[ -z $(line RETIRE_RC_X86_64) ]] && pass "a channel not asked for is left alone" || fail "rc touched: $out"

plan --channels "edge rc stable" everywhere >/dev/null && fail "a package published everywhere was not refused"
grep -q "still published to every channel" "$T/err" && pass "a package still published everywhere asked for is refused" || fail "message: $(cat "$T/err")"
plan --channels "edge rc stable" icons >/dev/null && fail "a pkgbase built under another directory name was retired: $(cat "$T/err")"
pass "a pkgbase is matched to the recipe that builds it, whatever its directory is called"
out=$(plan --channels "stable" icon-theme) || fail "renamed pkgbase dir name should retire: $(cat "$T/err")"
[[ $(line RETIRE_STABLE_X86_64) == icon-theme && $(line RETIRE_STABLE_AARCH64) == icon-theme ]] &&
  pass "renamed pkgbase allows retiring the old directory name" || fail "icon-theme retire: $out"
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

# Disjoint-arch recipes sharing a pkgbase keep both arches regardless of dir order.
recipe dual-a "x86_64" "" dual; recipe dual-z "aarch64" "" dual
recipe dual2-a "aarch64" "" dual2; recipe dual2-z "x86_64" "" dual2
plan --channels "stable" dual >/dev/null && fail "disjoint dual retired"
plan --channels "stable" dual2 >/dev/null && fail "disjoint dual2 retired"
rm -rf "$T/pkgbuilds/dual-a"
out=$(plan --channels "stable" dual) || fail "partial disjoint retire failed: $(cat "$T/err")"
[[ $(line RETIRE_STABLE_X86_64) == dual && -z $(line RETIRE_STABLE_AARCH64) ]] &&
  pass "disjoint-arch recipes keep both arches and retire only a removed arch" || fail "disjoint: $out"

recipe upper-dir "aarch64" "" MyApp
out=$(plan --channels "stable" MyApp) || fail "uppercase pkgbase MyApp refused: $(cat "$T/err")"
[[ $(line RETIRE_STABLE_X86_64) == MyApp && -z $(line RETIRE_STABLE_AARCH64) ]] &&
  pass "uppercase pkgbase is accepted, retired on dropped arch, and kept on live arch" || fail "MyApp: $out"
rm -rf "$T/pkgbuilds/upper-dir"

# Ambiguous recipes, broken PKGBUILDs, and missing/empty roots fail closed with no RETIRE_* output.
expect_abort() {
  local desc=$1 pat=$2 out=""
  shift 2
  out=$(plan "$@") && fail "$desc should fail closed"
  [[ -z $out ]] && grep -qE "$pat" "$T/err" && pass "$desc" || fail "$desc: out=$out err=$(cat "$T/err")"
}
recipe ambig-a "any" "" ambig; recipe ambig-z "x86_64" "" ambig
expect_abort "ambiguous recipes stop the plan" "Ambiguous recipes for ambig on x86_64" --channels "stable" gone
rm -rf "$T/pkgbuilds/ambig-a" "$T/pkgbuilds/ambig-z"

# Unsupported-arch early returns after arch=() classify as unsupported, while
# failures before arch=() or on a supported arch always fail closed.
mkdir -p "$T/pkgbuilds/guard-after/.omarchy" "$T/pkgbuilds/guard-zero/.omarchy" "$T/pkgbuilds/any-carch/.omarchy"
printf 'arch=(aarch64)\n[[ $CARCH == aarch64 ]] || return 1\npkgname=guard-after\n' > "$T/pkgbuilds/guard-after/PKGBUILD"
printf 'arch=(aarch64)\n[[ $CARCH == aarch64 ]] || return 0\npkgname=guard-zero\n' > "$T/pkgbuilds/guard-zero/PKGBUILD"
printf 'pkgname=portable-%s\npkgver=1\npkgrel=1\narch=(any)\n' '${CARCH}' > "$T/pkgbuilds/any-carch/PKGBUILD"
for d in guard-after guard-zero any-carch; do echo '{"source": "local"}' > "$T/pkgbuilds/$d/.omarchy/package.json"; done
out=$(plan --channels "stable" guard-after guard-zero) || fail "unsupported-arch guard refused: $(cat "$T/err")"
[[ $(line RETIRE_STABLE_X86_64) == "guard-after guard-zero" && -z $(line RETIRE_STABLE_AARCH64) ]] &&
  pass "unsupported-arch early return (0 or non-zero) after arch=() retires only the unsupported arch" || fail "guard: $out"
plan --channels "stable" portable-x86_64 >/dev/null && fail "arch=(any) CARCH pkgbase retired"
grep -q "still published to every channel" "$T/err" &&
  (source "$ROOT/helpers/package-metadata.sh"; CI_ARCHES="x86_64 aarch64"; PKGBUILDS_DIR="$T/pkgbuilds"; declare -A M=(); package_load_recipe_map M aarch64 && [[ -n ${M[aarch64/portable-x86_64]:-} ]]) &&
  pass "arch=(any) uses first CI arch pkgbase on both architectures (including single-arch aarch64)" || fail "any-carch: $(cat "$T/err")"
rm -rf "$T/pkgbuilds/guard-after" "$T/pkgbuilds/guard-zero" "$T/pkgbuilds/any-carch"

# Asymmetric arch=(any) matches build-matrix: authoritative when first CI arch
# declares any, per-arch otherwise.
mkdir -p "$T/pkgbuilds/asym-any/.omarchy"
printf 'if [[ $CARCH == x86_64 ]]; then arch=(x86_64); pkgname=asym-x86; else arch=(any); pkgname=asym-arm; fi\n' > "$T/pkgbuilds/asym-any/PKGBUILD"
echo '{"source": "local"}' > "$T/pkgbuilds/asym-any/.omarchy/package.json"
(source "$ROOT/helpers/package-metadata.sh"; PKGBUILDS_DIR="$T/pkgbuilds"
  CI_ARCHES="x86_64 aarch64"
  declare -A M=(); package_load_recipe_map M x86_64 aarch64 && [[ -n ${M[x86_64/asym-x86]:-} && -n ${M[aarch64/asym-arm]:-} ]] || exit 1
  CI_ARCHES="aarch64 x86_64"
  declare -A N=(); package_load_recipe_map N x86_64 && [[ -n ${N[x86_64/asym-arm]:-} ]] || exit 1
  declare -A B=(); package_load_recipe_map B x86_64 aarch64 && [[ -n ${B[x86_64/asym-arm]:-} && -n ${B[aarch64/asym-arm]:-} ]]
) && pass "asymmetric arch=(any) matches build-matrix in both CI_ARCHES orders" || fail "asym-any"
rm -rf "$T/pkgbuilds/asym-any"

mkdir -p "$T/pkgbuilds/fail-before-arch/.omarchy"
printf 'pkgname=fail-before-arch\n[[ $CARCH == aarch64 ]] || return 1\narch=("$CARCH")\n' > "$T/pkgbuilds/fail-before-arch/PKGBUILD"
echo '{"source": "local"}' > "$T/pkgbuilds/fail-before-arch/.omarchy/package.json"
expect_abort "failure before arch=() stops the plan" "Cannot read pkgbuilds/fail-before-arch/PKGBUILD" --channels "stable" fail-before-arch
(source "$ROOT/helpers/package-metadata.sh"; PKGBUILDS_DIR="$T/pkgbuilds"; declare -A M=(); package_load_recipe_map M aarch64 && [[ ${M[aarch64/fail-before-arch]:-} == "$T/pkgbuilds/fail-before-arch" ]]) &&
  pass "single-arch aarch64 load succeeds even when recipe returns early before arch=() on x86_64" || fail "single-arch fail-before-arch"
rm -rf "$T/pkgbuilds/fail-before-arch"

for body in "return 1" "CARCH=aarch64; return 1" "set -- foo; return 1" "arch=(\$CARCH); [[ \$CARCH == aarch64 ]]" "arch=(\$CARCH); [[ \$CARCH == aarch64 ]] || exit 3" "if [[ \$CARCH == x86_64 ]]; then arch=(aarch64); else arch=(x86_64); fi; return 1" "exit 0" "unset arch"; do
  recipe broken "x86_64"
  printf "%s\n" "$body" >> "$T/pkgbuilds/broken/PKGBUILD"
  expect_abort "broken PKGBUILD ($body) stops the plan" "Cannot read pkgbuilds/broken/PKGBUILD" --channels "stable" gone
  rm -rf "$T/pkgbuilds/broken"
done

mkdir -p "$T/empty-pkgbuilds"
out=$(OMARCHY_PKGBUILDS="$T/no-such" "$ROOT/bin/unpublish-plan" --channels "stable" everywhere 2>"$T/err") && fail "missing root accepted"
[[ -z $out ]] && grep -q "Failed to scan" "$T/err" || fail "missing root: $out"
out=$(OMARCHY_PKGBUILDS="$T/empty-pkgbuilds" "$ROOT/bin/unpublish-plan" --channels "stable" everywhere 2>"$T/err") && fail "empty root accepted"
[[ -z $out ]] && grep -q "No recipes found" "$T/err" && pass "missing and empty recipe roots fail closed" || fail "empty root: $out"

(source "$ROOT/helpers/package-metadata.sh"; PKGBUILDS_DIR="$ROOT/pkgbuilds"; declare -A M=(); package_load_recipe_map M x86_64 aarch64) &&
  pass "the checked-in recipes load without ambiguity" || fail "the checked-in recipes do not load"
