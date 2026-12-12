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

make_pkg() { # make_pkg <out.pkg.tar.zst> <pkgname> <pkgver> [extra .PKGINFO lines...]
  local out=$1 name=$2 ver=$3 stage line
  shift 3
  stage=$(mktemp -d "$T/pkg.XXXXXX")
  {
    printf 'pkgname = %s\npkgver = %s\n' "$name" "$ver"
    for line in "$@"; do printf '%s\n' "$line"; done
  } >"$stage/.PKGINFO"
  (cd "$stage" && bsdtar --zstd -cf "$out" .PKGINFO)
}

# --reverse: a candidate that breaks a versioned dependency of a visible
# package in the channel's pacman.conf repository stack is reported; a lower
# repository entry shadowed by a higher repository, co-updated candidate, or
# conflicting package is not.
mkdir -p "$T/rev/sync" "$T/rev/pkgs"
cat >"$T/rev/pacman.conf" <<CONF
[options]
Architecture = auto
# [testing]
[promoted]
Server = stub
[omarchy]
Server = stub
[extra]
Server = stub
CONF
make_db "$T/rev/sync/promoted.db" "nvidia-utils 620.85.02-2"
make_db "$T/rev/sync/omarchy.db" "foo-sub 1.0-1 foo=1.0"
make_db "$T/rev/sync/extra.db" \
  "nvidia-open 620.73.04-3 linux nvidia-utils=620.73.04" \
  "nvidia-open-lts 1:620.73.04-4 linux-lts nvidia-utils=620.73.04" \
  "openai-codex-voice 0.173.0-1 openai-codex=0.173.0-1" \
  "plugin 1-1 app<2.0"

make_pkg "$T/rev/pkgs/nvidia-utils.pkg.tar.zst" nvidia-utils 620.85.02-2
make_pkg "$T/rev/pkgs/openai-codex.pkg.tar.zst" openai-codex 0.174.0-1 "conflict = openai-codex-voice"
make_pkg "$T/rev/pkgs/app-2.pkg.tar.zst" app 2.0-1
make_pkg "$T/rev/pkgs/app-19.pkg.tar.zst" app 1.9-1
make_pkg "$T/rev/pkgs/foo.pkg.tar.zst" foo 2.0-1
make_pkg "$T/rev/pkgs/foo-sub.pkg.tar.zst" foo-sub 2.0-1

python3 "$CHECK" --reverse "$T/rev/pacman.conf" "$T/rev/sync" "$T/rev/pkgs/nvidia-utils.pkg.tar.zst" >"$T/out" 2>&1 \
  && grep -qxF $'extra/nvidia-open\t620.73.04-3 depends on nvidia-utils=620.73.04, broken by nvidia-utils 620.85.02-2' "$T/out" \
  && grep -qxF $'extra/nvidia-open-lts\t1:620.73.04-4 depends on nvidia-utils=620.73.04, broken by nvidia-utils 620.85.02-2' "$T/out" \
  && [[ $(wc -l < "$T/out") -eq 2 ]] \
  && pass "reverse catches unshadowed Arch packages whose version pin a candidate breaks" || fail "reverse arch pins"

# Shadowing nvidia-open in [promoted] at a matching version clears it while leaving nvidia-open-lts broken.
make_db "$T/rev/sync/promoted.db" "nvidia-utils 620.85.02-2" "nvidia-open 620.85.02-1 linux nvidia-utils=620.85.02"
python3 "$CHECK" --reverse "$T/rev/pacman.conf" "$T/rev/sync" "$T/rev/pkgs/nvidia-utils.pkg.tar.zst" >"$T/out" 2>&1 \
  && ! grep -q $'extra/nvidia-open\t' "$T/out" \
  && grep -qxF $'extra/nvidia-open-lts\t1:620.73.04-4 depends on nvidia-utils=620.73.04, broken by nvidia-utils 620.85.02-2' "$T/out" \
  && pass "reverse ignores lower-priority entries shadowed by a higher repository" || fail "reverse shadowing"

# Conflicting packages (e.g. openai-codex conflicting with Arch's openai-codex-voice) cannot coexist.
python3 "$CHECK" --reverse "$T/rev/pacman.conf" "$T/rev/sync" "$T/rev/pkgs/openai-codex.pkg.tar.zst" >"$T/out" 2>&1 \
  && [[ ! -s "$T/out" ]] \
  && pass "reverse ignores dependants that conflict with the candidate" || fail "reverse conflicts"

# Range pins (<) and co-updated split packages in the same candidate set.
python3 "$CHECK" --reverse "$T/rev/pacman.conf" "$T/rev/sync" "$T/rev/pkgs/app-2.pkg.tar.zst" >"$T/out" 2>&1 \
  && grep -qxF $'extra/plugin\t1-1 depends on app<2.0, broken by app 2.0-1' "$T/out" \
  && python3 "$CHECK" --reverse "$T/rev/pacman.conf" "$T/rev/sync" "$T/rev/pkgs/app-19.pkg.tar.zst" >"$T/out" 2>&1 \
  && [[ ! -s "$T/out" ]] \
  && pass "reverse enforces version range pins" || fail "reverse range pins"

python3 "$CHECK" --reverse "$T/rev/pacman.conf" "$T/rev/sync" "$T/rev/pkgs/foo.pkg.tar.zst" >"$T/out" 2>&1 \
  && grep -qxF $'omarchy/foo-sub\t1.0-1 depends on foo=1.0, broken by foo 2.0-1' "$T/out" \
  && python3 "$CHECK" --reverse "$T/rev/pacman.conf" "$T/rev/sync" "$T/rev/pkgs/foo.pkg.tar.zst" "$T/rev/pkgs/foo-sub.pkg.tar.zst" >"$T/out" 2>&1 \
  && [[ ! -s "$T/out" ]] \
  && pass "reverse skips co-updated candidates while catching left-behind dependants" || fail "reverse co-updated"

# All-NUL ALARM desc records are skipped; truncated archives and invalid UTF-8 exit 2.
mkdir -p "$T/rev/nul/broken-1-1" "$T/rev/nul/ok-1-1"
dd if=/dev/zero of="$T/rev/nul/broken-1-1/desc" bs=64 count=1 status=none
printf '%%NAME%%\nok\n\n%%VERSION%%\n1-1\n\n' >"$T/rev/nul/ok-1-1/desc"
(cd "$T/rev/nul" && bsdtar -czf "$T/rev/sync/nul.db" -- *)
printf '[nul]\nServer = stub\n' >"$T/rev/nul.conf"
python3 "$CHECK" --reverse "$T/rev/nul.conf" "$T/rev/sync" "$T/rev/pkgs/foo.pkg.tar.zst" >"$T/out" 2>&1 \
  && [[ ! -s "$T/out" ]] \
  && pass "reverse skips all-NUL desc records from Arch Linux ARM" || fail "reverse nul desc"

head -c 20 "$T/edge.db" >"$T/trunc.db"
status=0; python3 "$CHECK" "$T/trunc.db" edge/x86_64 a >"$T/out" 2>&1 || status=$?
(( status == 2 )) && grep -q '^ERROR: could not check version pins:' "$T/out" \
  && { mkdir -p "$T/badutf/x-1-1"; printf '%%NAME%%\n\xff\n' >"$T/badutf/x-1-1/desc"; (cd "$T/badutf" && bsdtar -czf "$T/badutf.db" -- *); status=0; python3 "$CHECK" "$T/badutf.db" edge/x86_64 a >"$T/out" 2>&1 || status=$?; (( status == 2 )) && grep -q '^ERROR: could not check version pins: .*utf-8' "$T/out"; } \
  && pass "truncated archives and invalid UTF-8 exit 2 instead of mimicking a pin error" || fail "corrupt db exit $status"

# Fail closed on missing sync db, missing package, or empty pacman.conf.
status=0; python3 "$CHECK" --reverse "$T/rev/pacman.conf" "$T/missing-sync" "$T/rev/pkgs/foo.pkg.tar.zst" >"$T/out" 2>&1 || status=$?
(( status == 2 )) && grep -q 'no database at .*/missing-sync/promoted.db' "$T/out" \
  && { status=0; python3 "$CHECK" --reverse "$T/rev/pacman.conf" "$T/rev/sync" "$T/rev/pkgs/missing.pkg.tar.zst" >"$T/out" 2>&1 || status=$?; (( status == 2 )) && grep -q 'no package at .*/missing.pkg.tar.zst' "$T/out"; } \
  && { printf '[options]\n' >"$T/rev/empty.conf"; status=0; python3 "$CHECK" --reverse "$T/rev/empty.conf" "$T/rev/sync" "$T/rev/pkgs/foo.pkg.tar.zst" >"$T/out" 2>&1 || status=$?; (( status == 2 )) && grep -q 'no repositories in .*/empty.conf' "$T/out"; } \
  && pass "reverse fails closed on missing sync db, missing package, or empty pacman.conf" || fail "reverse fail closed"
