#!/bin/bash
# Self-test for helpers/check-repo-deps.py against hand-built channel databases.
# Needs bsdtar, vercmp and python (run in the Arch test container).
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
CHECK="$ROOT/helpers/check-repo-deps.py"

pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; cat "$T/out"; exit 1; }

make_db() { # make_db <db> "name version [dependency...]"...
  local db=$1 stage entry name ver
  shift
  stage=$(mktemp -d "$T/stage.XXXXXX")
  for entry in "$@"; do
    read -r name ver deps <<<"$entry"
    mkdir -p "$stage/$name-$ver"
    {
      printf '%%FILENAME%%\n%s-%s-any.pkg.tar.zst\n\n%%NAME%%\n%s\n\n%%BASE%%\n%s\n\n%%VERSION%%\n%s\n\n' "$name" "$ver" "$name" "$name" "$ver"
      [[ -z ${deps:-} ]] || printf '%%DEPENDS%%\n%s\n\n' "${deps// /$'\n'}"
    } >"$stage/$name-$ver/desc"
  done
  (cd "$stage" && bsdtar -czf "$db" -- *)
}

make_db "$T/edge.db" "a 1-1" "b 1-1 a=1-2" "c 1-1 a=1" "d 1-1 a<1 glibc>=2"
status=0; python3 "$CHECK" "$T/edge.db" edge/x86_64 b c d >"$T/out" 2>&1 || status=$?
(( status == 1 )) && grep -q 'b 1-1 depends on a=1-2, but edge/x86_64 serves a 1-1' "$T/out" \
  && grep -q 'd 1-1 depends on a<1, but edge/x86_64 serves a 1-1' "$T/out" && ! grep -q '^ERROR: c ' "$T/out" \
  && pass "an unmet pin fails, a pin without pkgrel matches any pkgrel, and names it does not serve are Arch's" \
  || fail "check mode"
status=0; python3 "$CHECK" "$T/missing.db" edge/x86_64 a >"$T/out" 2>&1 || status=$?
(( status == 2 )) && pass "a missing database cannot be checked" || fail "missing database exit $status"

# b pins c 2 and c pins a d that does not move: c waits, so b waits too.
# a copies nothing new and e pins nothing, so neither is held.
make_db "$T/rc.db" "a 1-1" "b 1-1" "c 1-1" "d 1-1"
make_db "$T/src.db" "a 1-1 b=2-1" "b 2-1 c=2-1" "c 2-1 d=2-1" "e 1-1"
python3 "$CHECK" --plan "$T/src.db" "$T/rc.db" rc/x86_64 a b c e >"$T/out" 2>&1 || fail "plan mode"
[[ "$(cut -f1 "$T/out" | tr '\n' ' ')" == "c b " ]] \
  && grep -q $'^b\tb pins c=2-1, which rc/x86_64 would serve as 1-1$' "$T/out" \
  && grep -q $'^c\tc pins d=2-1, which rc/x86_64 would serve as 1-1$' "$T/out" \
  && pass "plan holds what must wait, follows the cascade, and lets the rest move" || fail "plan holds"
python3 "$CHECK" --plan "$T/src.db" "$T/none.db" rc/x86_64 c >"$T/out" 2>&1 && [[ ! -s "$T/out" ]] \
  && pass "plan treats a missing destination as empty" || fail "missing destination"
status=0; python3 "$CHECK" --plan "$T/missing.db" "$T/rc.db" rc/x86_64 a >"$T/out" 2>&1 || status=$?
(( status == 2 )) && pass "plan cannot run without its source" || fail "missing source exit $status"
