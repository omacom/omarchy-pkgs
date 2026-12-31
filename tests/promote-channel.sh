#!/bin/bash
# Self-test for bin/promote-channel against a local directory as the remote.
# Needs repo-add, gpg, rclone, bsdtar, vercmp (run in the Arch test container).
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
T=$(mktemp -d); chmod 755 "$T"; trap 'rm -rf "$T"' EXIT
REMOTE="$T/r2"; mkdir -p "$REMOTE"

# throwaway signing key
export GNUPGHOME="$T/g"; mkdir -m700 "$GNUPGHOME"
gpg --batch --quiet --passphrase '' --quick-gen-key 'Test <t@t>' ed25519 sign 0 2>/dev/null
export GPG_PRIVATE_KEY=$(gpg --batch --armor --export-secret-keys 'Test <t@t>') GPG_PASSPHRASE=''
unset GNUPGHOME

# The tooling reads recipes from its own checkout (helpers/paths.sh), so run
# a copy of it whose pkgbuilds/ holds the fixtures.
BIN="$T/root/bin"
mkdir -p "$BIN"
cp -r "$ROOT/helpers" "$T/root/"
cp -r "$ROOT/release" "$T/root/"
cp "$ROOT/bin/promote-channel" "$ROOT/bin/publish-artifact" "$ROOT/bin/unpublish-plan" "$BIN/"
PKGBUILDS_DIR="$T/root/pkgbuilds"
recipe() { # recipe <dir> <metadata json> [pkgbase] [arch]
  mkdir -p "$PKGBUILDS_DIR/$1/.omarchy"
  echo "${3:+pkgbase=$3 }pkgname=$1 arch=(${4:-x86_64})" > "$PKGBUILDS_DIR/$1/PKGBUILD"
  echo "$2" > "$PKGBUILDS_DIR/$1/.omarchy/package.json"
}
recipe alpha '{"source": "local"}'
# A directory need not be named after the pkgbase it builds.
recipe split-recipe '{"source": "local"}' split
recipe fast '{"source": "local", "release_ring": "fast"}'
recipe pinned '{"source": "local", "pinned": true}'
recipe ahead '{"source": "local"}'
recipe big '{"source": "local"}'
# Built for x86_64 once; the recipe has since dropped it.
recipe dropped '{"source": "local"}' "" aarch64

# minimal real packages via makepkg; a second name makes a split package
mkpkg() { # [DEPENDS="dep ..."] mkpkg <base> <pkgrel> [second pkgname]
  local d="$T/src/$1-${PKGVER:+$PKGVER-}$2"; mkdir -p "$d"; cd "$d"
  {
    if [[ -n ${3:-} ]]; then
      printf 'pkgbase=%s\npkgname=(%s %s)\n' "$1" "$1" "$3"
      printf 'package_%s(){ install -Dm644 /dev/null "$pkgdir/usr/share/%s"; }\n' "$1" "$1"
      printf 'package_%s(){ install -Dm644 /dev/null "$pkgdir/usr/share/%s"; }\n' "$3" "$3"
    else
      printf 'pkgname=%s\npackage(){ install -Dm644 /dev/null "$pkgdir/usr/share/%s-%s"; }\n' "$1" "$1" "$2"
    fi
    printf 'pkgver=%s\npkgrel=%s\narch=(x86_64)\ndepends=(%s)\n' "${PKGVER:-1.0}" "$2" "${DEPENDS:-}"
  } > PKGBUILD
  if (( EUID == 0 )); then
    id -u fixture >/dev/null 2>&1 || useradd -m fixture
    chmod 755 "$T/src"; chown -R fixture "$d"
    runuser -u fixture -- env CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  else
    CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  fi
  ls "$d"/*.pkg.tar.zst
}

pub() { # pub <mirror> <files...>
  local mirror=$1; shift
  "$BIN/publish-artifact" --remote "$REMOTE" --mirror "$mirror" --arch x86_64 "$@" >"$T/out" 2>&1 || { cat "$T/out"; exit 1; }
}
promote() { "$BIN/promote-channel" --remote "$REMOTE" --from edge --to rc --arch x86_64 --record "$T/record" "$@" >"$T/out" 2>&1; }
entries() { tar -tf "$REMOTE/$1/x86_64/omarchy.db.tar.zst" | grep '/$' | tr -d / | sort | tr '\n' ' '; }
plan_action() { jq -r --arg n "$1" 'select(.type=="plan" and .name==$n) | .action' "$T/record" | tail -1; }
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; cat "$T/out"; exit 1; }

REAL_RCLONE=$(command -v rclone)
FAKEBIN="$T/fakebin"; mkdir -p "$FAKEBIN"
cat <<RCLONE_EOF > "$FAKEBIN/rclone"
#!/bin/bash
if [[ \${1:-} == lsf && -n \${FAIL_LSF_RC:-} ]]; then
  if [[ -z \${FAIL_LSF_MATCH:-} || \${2:-} == *"\$FAIL_LSF_MATCH"* ]]; then
    [[ -n \${FAIL_LSF_STDOUT:-} ]] && printf '%s\n' "\$FAIL_LSF_STDOUT"
    echo "simulated rclone lsf failure on \${2:-} (rc=\$FAIL_LSF_RC)" >&2
    exit "\$FAIL_LSF_RC"
  fi
fi
if [[ \${1:-} == copyto && -n \${FAIL_COPYTO_RC:-} ]]; then
  if [[ -z \${FAIL_COPYTO_MATCH:-} || \${2:-} == *"\$FAIL_COPYTO_MATCH"* ]]; then
    echo "simulated rclone copyto failure on \${2:-} (rc=\$FAIL_COPYTO_RC)" >&2
    exit "\$FAIL_COPYTO_RC"
  fi
fi
if [[ \${1:-} == copy && -n \${RACE_CORRUPT_OBJ:-} && \${3:-} == *rc/x86_64* ]]; then
  cp "$REMOTE/edge/x86_64/\$RACE_CORRUPT_OBJ" "$REMOTE/rc/x86_64/\$RACE_CORRUPT_OBJ"
  printf x00x01x02x03 | dd of="$REMOTE/rc/x86_64/\$RACE_CORRUPT_OBJ" bs=1 seek=20 count=4 conv=notrunc status=none
  exec "$REAL_RCLONE" "\$@"
fi
if [[ \${1:-} == lsf && -n \${RACE_CORRUPT_OBJ:-} && \$* == *"--hash md5"* && \$* == *rc/x86_64* ]]; then
  out=\$("$REAL_RCLONE" "\$@") || exit \$?
  printf '%s\n' "\$out" | sed -E 's/^([0-9]+);[0-9a-fA-F]+;(.*\.pkg\.tar\.zst)$/\1;;\2/'
  exit 0
fi
exec "$REAL_RCLONE" "\$@"
RCLONE_EOF
chmod +x "$FAKEBIN/rclone"

if (( EUID == 0 )); then
  id -u fixture >/dev/null 2>&1 || useradd -m fixture
  mkdir -p "$T/src"; chmod 755 "$T/src"
fi
mkpkg_par() {
  local pids=() spec
  for spec in "$@"; do
    # shellcheck disable=SC2086
    ( mkpkg $spec >/dev/null ) &
    pids+=($!)
  done
  local p; for p in "${pids[@]}"; do wait "$p"; done
}
pkgf() { ls "$T/src/$1-$2"/*.pkg.tar.zst; }
# rc: what stable users have now. edge: newer builds of most of it.
mkpkg_par "alpha 1" "fast 1" "pinned 1" "ahead 3" \
  "alpha 2" "split 1 split-extra" "fast 2" "pinned 2" "ahead 2" "big 1" "dropped 1" \
  "alpha 3" "split 2 split-extra" "big 2" "alpha 4" "big 3"
pub rc --init $(pkgf alpha 1) $(pkgf fast 1) $(pkgf pinned 1) $(pkgf ahead 3)
pub edge --init $(pkgf alpha 2) $(pkgf split 1) $(pkgf fast 2) $(pkgf pinned 2) \
  $(pkgf ahead 2) $(pkgf big 1) $(pkgf dropped 1)
rc_before=$(entries rc)

: > "$T/record"
promote --dry-run && [[ "$(entries rc)" == "$rc_before" ]] \
  && [[ $(plan_action alpha) == promote && $(plan_action split-extra) == promote ]] \
  && pass "dry run plans the promotion and publishes nothing" || fail "dry run"

: > "$T/record"
promote || fail "promotion failed"
[[ "$(entries rc)" == "ahead-1.0-3 alpha-1.0-2 big-1.0-1 fast-1.0-1 pinned-1.0-1 split-1.0-1 split-extra-1.0-1 " ]] \
  && pass "newer and missing packages reach rc; nothing else changes" || fail "rc entries: $(entries rc)"

[[ $(plan_action fast) == hold && $(plan_action pinned) == hold && $(plan_action ahead) == hold ]] \
  && jq -e 'select(.name=="pinned") | .reason | test("pinned")' "$T/record" >/dev/null \
  && jq -e 'select(.name=="ahead") | .reason | test("rc is ahead")' "$T/record" >/dev/null \
  && jq -e 'select(.name=="dropped") | .reason | test("no longer builds for x86_64")' "$T/record" >/dev/null \
  && pass "fast ring, pinned, rc-ahead and dropped-arch packages are held back, each with its reason" || fail "hold reasons"

cmp -s "$REMOTE/edge/x86_64/alpha-1.0-2-x86_64.pkg.tar.zst" "$REMOTE/rc/x86_64/alpha-1.0-2-x86_64.pkg.tar.zst" \
  && [[ -f "$REMOTE/rc/x86_64/alpha-1.0-2-x86_64.pkg.tar.zst.sig" ]] \
  && pass "rc serves the same bytes edge does, signed" || fail "promoted bytes differ"

jq -e -s '[.[] | select(.type=="slot")] | length == 1 and .[0].status == "published" and (.[0].packages | index("split-extra-1.0-1-x86_64"))' "$T/record" >/dev/null \
  && pass "the record names every published package in its slot" || fail "slot record: $(cat "$T/record")"

: > "$T/record"
promote && grep -q 'already up to date' "$T/out" && [[ $(plan_action alpha) == current ]] \
  && pass "a second run finds nothing to do" || fail "rerun"

# Server-side promotion accepts --batch-bytes for compatibility and publishes
# all packages (including split packages) in one atomic slot.
pub edge $(pkgf alpha 3) $(pkgf split 2) $(pkgf big 2)
: > "$T/record"
promote --batch-bytes 1 || fail "promotion with --batch-bytes failed"
jq -e -s '[.[] | select(.type=="slot")] | length == 1 and all(.status == "published")' "$T/record" >/dev/null \
  && jq -e -s '[.[] | select(.type=="slot") | .packages | select(index("split-1.0-2-x86_64"))] | length == 1 and (.[0] | index("split-extra-1.0-2-x86_64"))' "$T/record" >/dev/null \
  && [[ "$(entries rc)" == "ahead-1.0-3 alpha-1.0-3 big-1.0-2 fast-1.0-1 pinned-1.0-1 split-1.0-2 split-extra-1.0-2 " ]] \
  && pass "server-side promotion accepts --batch-bytes and publishes in one slot" || fail "batches: $(cat "$T/record")"

# A named pkgbase limits the run to it.
pub edge $(pkgf alpha 4) $(pkgf big 3)
: > "$T/record"
promote alpha && [[ "$(entries rc)" == "ahead-1.0-3 alpha-1.0-4 big-1.0-2 fast-1.0-1 pinned-1.0-1 split-1.0-2 split-extra-1.0-2 " ]] \
  && pass "naming a pkgbase promotes only that one" || fail "named promotion: $(entries rc)"
if promote nosuch; then fail "an unknown pkgbase should refuse"; else grep -q 'not a pkgbase in edge/x86_64 or a recipe' "$T/out" && pass "an unknown pkgbase is refused" || fail "unknown pkgbase reason"; fi
recipe elsewhere '{"source": "local"}'
promote elsewhere && grep -q 'not in edge/x86_64; skipping' "$T/out" \
  && pass "a recipe this architecture has not published is skipped, not refused" || fail "other-arch recipe"
recipe armonly '{"source": "local"}' "" aarch64
promote armonly && grep -q 'armonly does not build for x86_64; skipping it' "$T/out" && ! grep -q 'armonly is not in' "$T/out" \
  && pass "a recipe that does not build this architecture is skipped without a warning" || fail "arch-only recipe"

# --expect: only the files that were checked may move.
pub edge $(mkpkg alpha 5)
printf '%s\n' big-1.0-3-x86_64.pkg.tar.zst > "$T/expect"
if promote --expect "$T/expect" alpha; then fail "a plan other than the checked one should refuse"; else
  grep -q 'not the one that was checked' "$T/out" && [[ "$(entries rc)" == *"alpha-1.0-4 "* ]] \
    && pass "a plan that differs from the checked files publishes nothing" || fail "--expect mismatch"
fi
printf '%s\n' alpha-1.0-5-x86_64.pkg.tar.zst > "$T/expect"
promote --expect "$T/expect" alpha && [[ "$(entries rc)" == *"alpha-1.0-5 "* ]] \
  && pass "the checked plan publishes" || fail "--expect match: $(entries rc)"

# A source file that does not match its database entry is never published.
f="$REMOTE/edge/x86_64/big-1.0-3-x86_64.pkg.tar.zst"
cp "$f" "$T/good"; echo tampered >> "$f"
: > "$T/record"
if promote big; then fail "a corrupt source file should refuse"; else
  grep -q 'does not match its database entry' "$T/out" && [[ "$(entries rc)" == *"big-1.0-2 "* ]] \
    && jq -e -s '[.[] | select(.type=="slot")] | .[0].status == "failed"' "$T/record" >/dev/null \
    && pass "a corrupt source file fails its slot and leaves rc alone" || fail "corrupt source"
fi
cp "$T/good" "$f"

if "$BIN/promote-channel" --remote "$REMOTE" --from edge --to stable --arch x86_64 >"$T/out" 2>&1; then
  fail "edge -> stable should refuse"
else grep -q 'refusing edge -> stable' "$T/out" && pass "channels only move one step forward" || fail "direction reason"; fi

# Transient rclone lsf errors on either source or destination must fail closed
# and leave the destination untouched.
rc_db_before=$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")
if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=5 FAIL_LSF_MATCH="/edge/" promote; then
  fail "rclone lsf error on source should fail closed"
else
  grep -q "Failed to list" "$T/out" && grep -q "simulated rclone lsf failure" "$T/out" \
    && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$rc_db_before" ]] \
    && pass "rclone lsf error on source fails closed" || fail "source lsf error"
fi
if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=1 FAIL_LSF_MATCH="/rc/" promote; then
  fail "rclone lsf error on destination should fail closed"
else
  grep -q "Failed to list" "$T/out" && grep -q "simulated rclone lsf failure" "$T/out" \
    && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$rc_db_before" ]] \
    && pass "rclone lsf error on destination fails closed and preserves rc db" || fail "dest lsf error"
fi

# Brand-new destination channel (stable does not exist yet): refuse without --init
# for both missing dir and empty dir, and fail closed on non-3 rclone lsf error
# even with --init.
if "$BIN/promote-channel" --remote "$REMOTE" --from rc --to stable --arch x86_64 >"$T/out" 2>&1; then
  fail "missing destination dir without --init should refuse"
else
  grep -q "Failed to list" "$T/out" && [[ ! -e "$REMOTE/stable/x86_64/omarchy.db.tar.zst" ]] \
    && pass "promote refuses missing destination dir without --init" || fail "promote missing dest"
fi
mkdir -p "$REMOTE/stable/x86_64"
if "$BIN/promote-channel" --remote "$REMOTE" --from rc --to stable --arch x86_64 >"$T/out" 2>&1; then
  fail "empty destination without --init should refuse"
else
  grep -q -- "--init" "$T/out" && [[ ! -e "$REMOTE/stable/x86_64/omarchy.db.tar.zst" ]] \
    && pass "promote refuses empty destination without --init" || fail "promote empty dest"
fi
if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=5 FAIL_LSF_MATCH="/stable/" "$BIN/promote-channel" --init --remote "$REMOTE" --from rc --to stable --arch x86_64 >"$T/out" 2>&1; then
  fail "rclone lsf error on destination with --init should fail closed"
else
  grep -q "Failed to list" "$T/out" && [[ ! -e "$REMOTE/stable/x86_64/omarchy.db.tar.zst" ]] \
    && pass "promote with --init still fails closed on rclone lsf error" || fail "promote --init lsf error"
fi
# Partial database artifact (omarchy.db without omarchy.db.tar.zst) must be
# refused even with --init.
touch "$REMOTE/stable/x86_64/omarchy.db"
if "$BIN/promote-channel" --init --remote "$REMOTE" --from rc --to stable --arch x86_64 >"$T/out" 2>&1; then
  fail "partial db artifacts at destination should refuse even with --init"
else
  grep -q 'partial database artifacts' "$T/out" && [[ ! -e "$REMOTE/stable/x86_64/omarchy.db.tar.zst" ]] \
    && pass "promote --init refuses partial destination db artifacts" || fail "promote partial db"
fi
rm "$REMOTE/stable/x86_64/omarchy.db"
# A valid 0-entry omarchy.db.tar.zst is an initialized empty channel and must
# not abort under set -e during dry-run planning.
tar --zstd -cf "$REMOTE/stable/x86_64/omarchy.db.tar.zst" -T /dev/null
"$BIN/promote-channel" --dry-run --remote "$REMOTE" --from rc --to stable --arch x86_64 >"$T/out" 2>&1 \
  && pass "promote reads a valid empty destination db without --init" || fail "empty destination db"
rm "$REMOTE/stable/x86_64/omarchy.db.tar.zst"
rmdir "$REMOTE/stable/x86_64"

# Failed listing that already emitted omarchy.db.tar.zst must still fail closed.
if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=1 FAIL_LSF_MATCH="/rc/" FAIL_LSF_STDOUT=omarchy.db.tar.zst promote; then
  fail "failed rclone lsf emitting db name should fail closed"
else
  grep -q 'Failed to list' "$T/out" \
    && pass "promote fails closed when rclone lsf emits db name before failing" || fail "promote partial stdout"
fi

# Failed database downloads and unreadable archives on either source or
# destination must fail closed (guards against set -e being disabled on read_db)
# and leave the destination database untouched.
if PATH="$FAKEBIN:$PATH" FAIL_COPYTO_RC=1 FAIL_COPYTO_MATCH="/edge/" promote --dry-run; then
  fail "rclone copyto failure on source db should fail closed"
else
  grep -q 'simulated rclone copyto failure' "$T/out" && ! grep -q 'has .* packages' "$T/out" \
    && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$rc_db_before" ]] \
    && pass "rclone copyto error on source db fails closed and preserves rc db" || fail "source copyto error"
fi
if PATH="$FAKEBIN:$PATH" FAIL_COPYTO_RC=1 FAIL_COPYTO_MATCH="/rc/" promote --dry-run; then
  fail "rclone copyto failure on destination db should fail closed"
else
  grep -q 'simulated rclone copyto failure' "$T/out" && ! grep -q 'has .* packages' "$T/out" \
    && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$rc_db_before" ]] \
    && pass "rclone copyto error on destination db fails closed and preserves rc db" || fail "dest copyto error"
fi

cp "$REMOTE/edge/x86_64/omarchy.db.tar.zst" "$T/edge.db.bak"
printf 'not a valid archive\n' > "$REMOTE/edge/x86_64/omarchy.db.tar.zst"
if promote --dry-run; then
  cp "$T/edge.db.bak" "$REMOTE/edge/x86_64/omarchy.db.tar.zst"
  fail "corrupt source db archive should fail closed"
else
  cp "$T/edge.db.bak" "$REMOTE/edge/x86_64/omarchy.db.tar.zst"
  grep -q 'bsdtar:' "$T/out" && ! grep -q 'has .* packages' "$T/out" && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$rc_db_before" ]] \
    && pass "corrupt source db archive fails closed before planning and preserves rc db" || fail "corrupt source db"
fi

cp "$REMOTE/rc/x86_64/omarchy.db.tar.zst" "$T/rc.db.bak"
printf 'not a valid archive\n' > "$REMOTE/rc/x86_64/omarchy.db.tar.zst"
corrupt_rc_sum=$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")
if promote --dry-run; then
  cp "$T/rc.db.bak" "$REMOTE/rc/x86_64/omarchy.db.tar.zst"
  fail "corrupt destination db archive should fail closed"
else
  grep -q 'bsdtar:' "$T/out" && ! grep -q 'has .* packages' "$T/out" && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$corrupt_rc_sum" ]] || {
    cp "$T/rc.db.bak" "$REMOTE/rc/x86_64/omarchy.db.tar.zst"
    fail "corrupt destination db reached planning or was modified"
  }
  cp "$T/rc.db.bak" "$REMOTE/rc/x86_64/omarchy.db.tar.zst"
  pass "corrupt destination db archive fails closed before planning without overwriting rc db"
fi

# rc -> stable: pinned packages move there (stable gets the release pair by
# promotion); fast-ring ones are published at merge. Server-side promotion
# copies directly from rc to stable without invoking publish-artifact or GPG.
mv "$BIN/publish-artifact" "$BIN/publish-artifact.real"
cat <<WRAP_EOF > "$BIN/publish-artifact"
#!/bin/bash
echo "unexpected publish-artifact invocation" >&2
exit 99
WRAP_EOF
chmod +x "$BIN/publish-artifact"
: > "$T/record"
env -u GPG_PRIVATE_KEY -u GPG_PASSPHRASE "$BIN/promote-channel" --init --batch-bytes 1 --remote "$REMOTE" --from rc --to stable --arch x86_64 --record "$T/record" >"$T/out" 2>&1 || fail "rc -> stable"
mv "$BIN/publish-artifact.real" "$BIN/publish-artifact"
cmp -s "$REMOTE/rc/x86_64/pinned-1.0-1-x86_64.pkg.tar.zst.sig" "$REMOTE/stable/x86_64/pinned-1.0-1-x86_64.pkg.tar.zst.sig" \
  && [[ -f "$REMOTE/stable/x86_64/omarchy.files.tar.zst" && -f "$REMOTE/stable/x86_64/omarchy.files" && -f "$REMOTE/stable/x86_64/omarchy.db" ]] \
  && pass "server-side promote --init runs without GPG or publish-artifact and copies .sig + metadata" || fail "server-side promote artifacts"

# Destination same-name collision with different bytes must refuse and leave destination DB untouched.
pub edge $(mkpkg alpha 6)
printf 'corrupt-dest-bytes' > "$REMOTE/rc/x86_64/alpha-1.0-6-x86_64.pkg.tar.zst"
rc_db_pre_coll=$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")
if promote alpha; then
  rm -f "$REMOTE/rc/x86_64/alpha-1.0-6-x86_64.pkg.tar.zst"
  fail "destination collision with different bytes should refuse"
else
  rm -f "$REMOTE/rc/x86_64/alpha-1.0-6-x86_64.pkg.tar.zst"
  grep -q 'DIFFERENT bytes, refusing to overwrite' "$T/out" \
    && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$rc_db_pre_coll" ]] \
    && pass "destination collision with different bytes fails closed" || fail "dest collision"
fi
[[ $(plan_action pinned) == promote && $(plan_action fast) == hold ]] && [[ "$(entries stable)" == *"pinned-1.0-1 "* ]] \
  && pass "rc -> stable carries the pinned pair and holds the fast ring" || fail "stable promotion: $(entries stable)"

# --fast-ring: rc and stable catch up with edge for fast-ring packages only,
# from edge directly.
fastring() { "$BIN/promote-channel" --remote "$REMOTE" --fast-ring --from edge --arch x86_64 --record "$T/record" "$@" >"$T/out" 2>&1; }
: > "$T/record"
fastring --to rc || fail "fast-ring sync to rc"
[[ $(plan_action fast) == promote && $(plan_action alpha) == hold ]] && [[ "$(entries rc)" == *"fast-1.0-2 "* ]] \
  && jq -e 'select(.name=="alpha") | .reason == "not on the fast ring"' "$T/record" >/dev/null \
  && cmp -s "$REMOTE/edge/x86_64/fast-1.0-2-x86_64.pkg.tar.zst" "$REMOTE/rc/x86_64/fast-1.0-2-x86_64.pkg.tar.zst" \
  && pass "--fast-ring brings rc in line with edge, fast-ring packages only" || fail "fast-ring rc: $(entries rc)"
: > "$T/record"
fastring --to stable && [[ "$(entries stable)" == *"fast-1.0-2 "* ]] && [[ $(plan_action alpha) == hold ]] \
  && pass "--fast-ring goes from edge straight to stable" || fail "fast-ring stable: $(entries stable)"
: > "$T/record"
fastring --to rc && [[ $(plan_action fast) == current ]] && pass "--fast-ring is a no-op once the channels agree" || fail "fast-ring rerun"
if "$BIN/promote-channel" --remote "$REMOTE" --fast-ring --from rc --to stable --arch x86_64 >"$T/out" 2>&1; then
  fail "--fast-ring from rc should refuse"
else grep -q 'fast ring follows edge' "$T/out" && pass "--fast-ring only follows edge" || fail "fast-ring direction reason"; fi

# Missing .sig in source refuses and leaves destination DB untouched.
pub edge $(mkpkg alpha 7)
mv "$REMOTE/edge/x86_64/alpha-1.0-7-x86_64.pkg.tar.zst.sig" "$T/alpha7.sig.bak"
rc_db_pre_sig=$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")
if promote alpha; then
  mv "$T/alpha7.sig.bak" "$REMOTE/edge/x86_64/alpha-1.0-7-x86_64.pkg.tar.zst.sig"
  fail "missing source .sig should refuse"
else
  mv "$T/alpha7.sig.bak" "$REMOTE/edge/x86_64/alpha-1.0-7-x86_64.pkg.tar.zst.sig"
  grep -q 'is missing in edge' "$T/out" && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$rc_db_pre_sig" ]] \
    && pass "missing source .sig refuses and preserves rc db" || fail "missing source .sig"
fi

# Destination .sig collision with different bytes refuses; identical-byte package + .sig reuse succeeds.
cp "$REMOTE/edge/x86_64/alpha-1.0-7-x86_64.pkg.tar.zst" "$REMOTE/rc/x86_64/alpha-1.0-7-x86_64.pkg.tar.zst"
printf 'wrong-sig-bytes' > "$REMOTE/rc/x86_64/alpha-1.0-7-x86_64.pkg.tar.zst.sig"
if promote alpha; then
  fail "destination .sig collision should refuse"
else
  grep -q 'DIFFERENT bytes, refusing to overwrite' "$T/out" \
    && pass "destination .sig collision with different bytes refuses" || fail "dest .sig collision"
fi
cp "$REMOTE/edge/x86_64/alpha-1.0-7-x86_64.pkg.tar.zst.sig" "$REMOTE/rc/x86_64/alpha-1.0-7-x86_64.pkg.tar.zst.sig"
promote alpha && grep -q 'Already published with identical bytes, reusing: alpha-1.0-7-x86_64.pkg.tar.zst' "$T/out" \
  && [[ "$(entries rc)" == *"alpha-1.0-7 "* ]] \
  && pass "identical destination package and .sig are reused cleanly" || fail "dest reuse"

# Missing omarchy.files.tar.zst on source fails closed and leaves rc db untouched.
pub edge $(mkpkg alpha 8)
rc_db_pre_files=$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")
if PATH="$FAKEBIN:$PATH" FAIL_COPYTO_RC=1 FAIL_COPYTO_MATCH="omarchy.files.tar.zst" promote alpha; then
  fail "failed omarchy.files.tar.zst pull should refuse"
else
  grep -q 'Failed to pull omarchy.files.tar.zst' "$T/out" && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$rc_db_pre_files" ]] \
    && pass "missing source omarchy.files.tar.zst fails closed" || fail "missing files db"
fi

# Duplicate pkgbase on CLI is deduplicated instead of failing splice-repo-db.
promote alpha alpha && [[ "$(entries rc)" == *"alpha-1.0-8 "* ]] \
  && pass "duplicate pkgbase on CLI is deduplicated cleanly" || fail "duplicate CLI pkgbase"

# Post-copy verification refuses a raced same-size empty-MD5 package in destination.
pub edge $(mkpkg alpha 9)
rc_db_pre_race=$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")
if PATH="$FAKEBIN:$PATH" RACE_CORRUPT_OBJ="alpha-1.0-9-x86_64.pkg.tar.zst" promote alpha; then
  fail "raced empty-MD5 package with different bytes should refuse before DB upload"
else
  grep -q 'Destination checksum mismatch' "$T/out" && [[ "$(sha256sum "$REMOTE/rc/x86_64/omarchy.db.tar.zst")" == "$rc_db_pre_race" ]] \
    && pass "post-copy empty-MD5 mismatch refuses and leaves rc db untouched" || fail "post-copy empty-MD5 race"
fi

# Pinned prereleases (alpha/beta/rc) in rc must be refused before reaching stable.
for pre_ver in 4.1.0alpha1 4.1.0beta2 4.1.0rc1; do
  PKGVER="$pre_ver" pub rc $(PKGVER="$pre_ver" mkpkg pinned 1)
  stable_db_pre=$(sha256sum "$REMOTE/stable/x86_64/omarchy.db.tar.zst")
  if "$BIN/promote-channel" --remote "$REMOTE" --from rc --to stable --arch x86_64 --record "$T/record" pinned >"$T/out" 2>&1; then
    fail "pinned prerelease $pre_ver should be refused on stable"
  else
    grep -q "Refusing to promote pinned prerelease pinned ${pre_ver}-1 into stable" "$T/out" \
      && [[ "$(sha256sum "$REMOTE/stable/x86_64/omarchy.db.tar.zst")" == "$stable_db_pre" ]] \
      && [[ ! -e "$REMOTE/stable/x86_64/pinned-${pre_ver}-1-x86_64.pkg.tar.zst" ]] \
      && pass "pinned prerelease ${pre_ver}-1 is refused before copying to stable" || fail "pinned prerelease $pre_ver"
  fi
done
if "$BIN/promote-channel" --remote "$REMOTE" --dry-run --from rc --to stable --arch x86_64 pinned >"$T/out" 2>&1; then
  fail "pinned prerelease dry-run on stable should also refuse"
else
  grep -q "Refusing to promote pinned prerelease pinned 4.1.0rc1-1 into stable" "$T/out" \
    && pass "pinned prerelease dry-run on stable refuses fast" || fail "pinned prerelease dry-run"
fi
# Final release version of a pinned package still promotes to stable cleanly.
PKGVER=4.1.0 pub rc $(PKGVER=4.1.0 mkpkg pinned 1)
"$BIN/promote-channel" --remote "$REMOTE" --from rc --to stable --arch x86_64 --record "$T/record" pinned >"$T/out" 2>&1 \
  && [[ "$(entries stable)" == *"pinned-4.1.0-1 "* ]] \
  && pass "pinned final release 4.1.0-1 promotes cleanly to stable" || fail "pinned final release"

# --help prints the full header comment and never leaks executable code.
help_out=$("$BIN/promote-channel" --help)
if grep -q '^set -euo pipefail' <<<"$help_out" || ! grep -q 'OMARCHY_PUBLISH_PREFIX' <<<"$help_out"; then
  fail "--help output is truncated or leaked executable code"
else
  pass "--help prints the full header comment cleanly"
fi

# Stale <pkgbase>-debug pruning when a newer pkgbase stops emitting -debug,
# including recovery after an earlier crashed omarchy.files.tar.zst upload.
recipe dbgpkg '{"source": "local"}'
pub edge $(mkpkg dbgpkg 1 dbgpkg-debug)
promote dbgpkg && [[ "$(entries rc)" == *"dbgpkg-1.0-1 "* && "$(entries rc)" == *"dbgpkg-debug-1.0-1 "* ]] \
  || fail "seed dbgpkg + dbgpkg-debug in rc"
# Simulate crashed prior run leaving dbgpkg-1.0-2 + dbgpkg-debug-1.0-2 in rc omarchy.files.tar.zst.
pub edge $(mkpkg dbgpkg 2 dbgpkg-debug)
python3 "$ROOT/helpers/splice-repo-db.py" \
  --src-db "$REMOTE/edge/x86_64/omarchy.db.tar.zst" --src-files "$REMOTE/edge/x86_64/omarchy.files.tar.zst" \
  --dst-db "$REMOTE/rc/x86_64/omarchy.db.tar.zst" --dst-files "$REMOTE/rc/x86_64/omarchy.files.tar.zst" \
  --out-db "$T/unused.db.tar.zst" --out-files "$REMOTE/rc/x86_64/omarchy.files.tar.zst" \
  --manifest "$T/unused.tsv" dbgpkg dbgpkg-debug >/dev/null
# Now edge upgrades dbgpkg to 1.0-3 WITHOUT dbgpkg-debug (publish-artifact prunes it on edge).
pub edge $(mkpkg dbgpkg 3)
[[ "$(entries edge)" != *"dbgpkg-debug-"* ]] || fail "edge should have pruned dbgpkg-debug"
promote dbgpkg \
  && [[ "$(entries rc)" == *"dbgpkg-1.0-3 "* && "$(entries rc)" != *"dbgpkg-debug-"* ]] \
  && [[ -f "$REMOTE/rc/x86_64/dbgpkg-debug-1.0-1-x86_64.pkg.tar.zst" ]] \
  && pass "stale <pkgbase>-debug is pruned from rc db and files while leaving bucket file intact" || fail "stale debug pruning: $(entries rc)"

# Finding 1: debug entry left ONLY in rc omarchy.files.tar.zst (not rc omarchy.db.tar.zst)
# is cleaned up when edge advances to a debug-free version.
recipe orphanbg '{"source": "local"}'
pub edge $(mkpkg orphanbg 1)
promote orphanbg && [[ "$(entries rc)" == *"orphanbg-1.0-1 "* ]] || fail "seed orphanbg 1 in rc"
pub edge $(mkpkg orphanbg 2 orphanbg-debug)
python3 "$T/root/helpers/splice-repo-db.py" \
  --src-db "$REMOTE/edge/x86_64/omarchy.db.tar.zst" --src-files "$REMOTE/edge/x86_64/omarchy.files.tar.zst" \
  --dst-db "$REMOTE/rc/x86_64/omarchy.db.tar.zst" --dst-files "$REMOTE/rc/x86_64/omarchy.files.tar.zst" \
  --out-db "$T/unused.db.tar.zst" --out-files "$REMOTE/rc/x86_64/omarchy.files.tar.zst" \
  --manifest "$T/unused.tsv" orphanbg orphanbg-debug >/dev/null
pub edge $(mkpkg orphanbg 3)
promote orphanbg \
  && [[ "$(entries rc)" == *"orphanbg-1.0-3 "* && "$(entries rc)" != *"orphanbg-debug-"* ]] \
  && pass "files-only orphan debug entry is cleaned up on debug-free upgrade" || fail "files-only orphan debug"

# Finding 2: already-current base in rc still prunes an older stale <base>-debug entry without copying packages.
recipe curdbg '{"source": "local"}'
pub edge $(mkpkg curdbg 1 curdbg-debug)
promote curdbg && [[ "$(entries rc)" == *"curdbg-debug-1.0-1 "* ]] || fail "seed curdbg 1 in rc"
pub edge $(mkpkg curdbg 2)
python3 "$T/root/helpers/splice-repo-db.py" \
  --src-db "$REMOTE/edge/x86_64/omarchy.db.tar.zst" --src-files "$REMOTE/edge/x86_64/omarchy.files.tar.zst" \
  --dst-db "$REMOTE/rc/x86_64/omarchy.db.tar.zst" --dst-files "$REMOTE/rc/x86_64/omarchy.files.tar.zst" \
  --out-db "$REMOTE/rc/x86_64/omarchy.db.tar.zst" --out-files "$REMOTE/rc/x86_64/omarchy.files.tar.zst" \
  --manifest "$T/unused.tsv" curdbg >/dev/null
cp "$REMOTE/rc/x86_64/omarchy.db.tar.zst" "$REMOTE/rc/x86_64/omarchy.db"
cp "$REMOTE/rc/x86_64/omarchy.files.tar.zst" "$REMOTE/rc/x86_64/omarchy.files"
[[ "$(entries rc)" == *"curdbg-1.0-2 "* && "$(entries rc)" == *"curdbg-debug-1.0-1 "* ]] || fail "pre-condition curdbg"
promote curdbg \
  && [[ "$(entries rc)" == *"curdbg-1.0-2 "* && "$(entries rc)" != *"curdbg-debug-"* ]] \
  && pass "already-current base prunes stale debug entry without copying packages" || fail "current-base stale debug"

# A package pinning a version rc would not serve stays in edge until what it
# pins is promoted with it, without holding up anything else.
recipe nu '{"source": "local"}'
recipe xi '{"source": "local"}'
recipe omicron '{"source": "local"}'
pub edge $(mkpkg nu 1)
promote nu && [[ "$(entries rc)" == *"nu-1.0-1 "* ]] || fail "seed nu 1 in rc"
pub edge $(mkpkg nu 2) $(DEPENDS="'nu=1.0-2'" mkpkg xi 1) $(mkpkg omicron 1)
: > "$T/record"
promote xi omicron && [[ "$(entries rc)" == *"omicron-1.0-1 "* && "$(entries rc)" != *"xi-"* ]] \
  && [[ $(plan_action xi) == hold ]] \
  && jq -e 'select(.name=="xi") | .reason | test("xi pins nu=1.0-2, which rc/x86_64 would serve as 1.0-1")' "$T/record" >/dev/null \
  && pass "a pin rc would not serve holds its base and nothing else" || fail "unserved pin"
promote nu xi && [[ "$(entries rc)" == *"nu-1.0-2 "*"xi-1.0-1 "* ]] \
  && pass "a pin promoted with its dependency is accepted" || fail "pin with its dependency refused"

# On the fast ring rc must equal edge, so a pin hold fails the run that a
# publish then retries, after promoting everything else.
recipe rho '{"source": "local"}'
recipe sigma '{"source": "local", "release_ring": "fast"}'
recipe tau '{"source": "local", "release_ring": "fast"}'
pub edge $(mkpkg rho 1)
promote rho && [[ "$(entries rc)" == *"rho-1.0-1 "* ]] || fail "seed rho 1 in rc"
pub edge $(mkpkg rho 2) $(DEPENDS="'rho=1.0-2'" mkpkg sigma 1) $(mkpkg tau 1)
: > "$T/record"
if fastring --to rc; then
  fail "--fast-ring with a pin hold should fail"
else
  [[ "$(entries rc)" == *"tau-1.0-1 "* && "$(entries rc)" != *"sigma-"* ]] && [[ $(plan_action sigma) == hold ]] \
    && grep -q 'Holding sigma' "$T/out" \
    && pass "--fast-ring promotes the rest and fails on a pin hold" || fail "fast-ring pin hold"
fi

# --simulate-world runs bin/simulate-world before uploading (and in --dry-run), probes $FROM before $TO, and never passes --allow-pending-rebuilds.
recipe upsilon '{"source": "local"}'
pub edge $(mkpkg upsilon 1)
SIMPROOT="$T/sim-prom-root"; cp -r "$T/root" "$SIMPROOT"
printf '#!/bin/bash\nprintf "%%s\n" "$*" > "%s/sim-prom-args"\nexit 1\n' "$T" > "$SIMPROOT/bin/simulate-world"
chmod +x "$SIMPROOT/bin/simulate-world"
before_rc=$(entries rc)
! "$SIMPROOT/bin/promote-channel" --remote "$REMOTE" --simulate-world --dry-run --from edge --to rc --arch x86_64 upsilon >"$T/out" 2>&1 \
  && grep -q 'Refusing promotion: world simulation failed' "$T/out" \
  && ! grep -q -- '--allow-pending-rebuilds' "$T/sim-prom-args" \
  && grep -q -- '--pkg-base-url https://pkgs.omarchy.org/edge/x86_64 --pkg-base-url https://pkgs.omarchy.org/rc/x86_64' "$T/sim-prom-args" \
  && [[ "$(entries rc)" == "$before_rc" ]] \
  && ! "$SIMPROOT/bin/promote-channel" --remote "$REMOTE" --simulate-world --from edge --to rc --arch x86_64 upsilon >"$T/out" 2>&1 \
  && grep -q 'Refusing promotion: world simulation failed' "$T/out" \
  && [[ "$(entries rc)" == "$before_rc" ]] \
  && pass "--simulate-world failure refuses dry-run and live promotion, probing source before dest" || fail "promote --simulate-world refusal"

# Atomic --retire: remove a retired shadow (with split + debug outputs) and promote
# a rebuilt consumer pinning a newer version in one atomic database write.
recipe oldshadow '{"source": "local"}'
recipe consumer '{"source": "local"}'
d_sh="$T/src/oldshadow-1"; mkdir -p "$d_sh"
cat > "$d_sh/PKGBUILD" <<'EOF'
pkgbase=oldshadow
pkgname=(oldshadow oldshadow-lib oldshadow-debug)
pkgver=1.0
pkgrel=1
arch=(x86_64)
package_oldshadow() { install -Dm644 /dev/null "$pkgdir/usr/share/oldshadow"; }
package_oldshadow-lib() { install -Dm644 /dev/null "$pkgdir/usr/share/oldshadow-lib"; }
package_oldshadow-debug() { install -Dm644 /dev/null "$pkgdir/usr/share/oldshadow-debug"; }
EOF
(
  cd "$d_sh"
  if (( EUID == 0 )); then
    chown -R fixture "$d_sh"
    runuser -u fixture -- env CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  else
    CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  fi
)
pub edge "$d_sh"/*.pkg.tar.zst $(DEPENDS="'oldshadow=1.0-1'" mkpkg consumer 1)
promote oldshadow consumer \
  && [[ "$(entries rc)" == *"oldshadow-1.0-1 "* && "$(entries rc)" == *"oldshadow-lib-1.0-1 "* && "$(entries rc)" == *"oldshadow-debug-1.0-1 "* && "$(entries rc)" == *"consumer-1.0-1 "* ]] \
  || fail "seed oldshadow + consumer in rc"

# Now retire oldshadow's recipe, unpublish it from edge (Phase 1), and publish rebuilt consumer 1.0-2 pinning oldshadow>=2.0.
rm -rf "$PKGBUILDS_DIR/oldshadow"
python3 "$ROOT/helpers/splice-repo-db.py" \
  --src-db "$REMOTE/edge/x86_64/omarchy.db.tar.zst" --src-files "$REMOTE/edge/x86_64/omarchy.files.tar.zst" \
  --dst-db "$REMOTE/edge/x86_64/omarchy.db.tar.zst" --dst-files "$REMOTE/edge/x86_64/omarchy.files.tar.zst" \
  --prune oldshadow --prune oldshadow-lib --prune oldshadow-debug \
  --out-db "$REMOTE/edge/x86_64/omarchy.db.tar.zst" --out-files "$REMOTE/edge/x86_64/omarchy.files.tar.zst" \
  --manifest "$T/unused.tsv" >/dev/null
cp "$REMOTE/edge/x86_64/omarchy.db.tar.zst" "$REMOTE/edge/x86_64/omarchy.db"
cp "$REMOTE/edge/x86_64/omarchy.files.tar.zst" "$REMOTE/edge/x86_64/omarchy.files"
pub edge $(DEPENDS="'oldshadow>=2.0'" mkpkg consumer 2)

# Without --retire, consumer 1.0-2 is held back because rc still serves oldshadow 1.0-1.
: > "$T/record"
promote --dry-run consumer \
  && [[ $(plan_action consumer) == hold ]] \
  || fail "consumer should be held without --retire: $(cat "$T/record")"

# Refusing --retire on a live recipe (alpha) or with --fast-ring.
! promote --retire alpha consumer && grep -q 'still publishes it there' "$T/out" \
  && ! "$BIN/promote-channel" --remote "$REMOTE" --fast-ring --from edge --to rc --arch x86_64 --retire oldshadow >"$T/out" 2>&1 \
  && grep -q -- '--retire cannot be used with --fast-ring' "$T/out" \
  && pass "--retire refuses live recipes and --fast-ring" || fail "--retire guards"

# --expect-retire mismatch refuses before publishing.
printf 'oldshadow\n' > "$T/wrong-retire.list"
before_rc=$(entries rc)
! promote --retire oldshadow --expect-retire "$T/wrong-retire.list" consumer \
  && grep -q 'This retire plan is not the one that was checked' "$T/out" \
  && [[ "$(entries rc)" == "$before_rc" ]] \
  && pass "--expect-retire mismatch refuses without publishing" || fail "--expect-retire mismatch"

# Atomic promote + retire with matching --expect-retire removes all 3 entries from
# both omarchy.db and omarchy.files while promoting consumer 1.0-2 in one slot.
printf 'oldshadow\noldshadow-debug\noldshadow-lib\n' > "$T/right-retire.list"
: > "$T/record"
promote --retire oldshadow --expect-retire "$T/right-retire.list" consumer \
  && [[ "$(entries rc)" == *"consumer-1.0-2 "* ]] \
  && [[ "$(entries rc)" != *"oldshadow-"* ]] \
  && [[ "$(tar -tf "$REMOTE/rc/x86_64/omarchy.files.tar.zst" | grep '/$' | tr -d / | sort | tr '\n' ' ')" != *"oldshadow-"* ]] \
  && [[ -f "$REMOTE/rc/x86_64/oldshadow-1.0-1-x86_64.pkg.tar.zst" ]] \
  && jq -e -s '[.[] | select(.type=="plan" and .action=="retire") | .name] | sort == ["oldshadow","oldshadow-debug","oldshadow-lib"]' "$T/record" >/dev/null \
  && jq -e -s '[.[] | select(.type=="slot")] | length == 1 and .[0].status == "published" and (.[0].retired | sort == ["oldshadow","oldshadow-debug","oldshadow-lib"])' "$T/record" >/dev/null \
  && pass "atomic --retire removes all split/debug entries while promoting rebuilt consumer in one slot" || fail "atomic --retire: $(cat "$T/out" "$T/record")"

# Repeating --retire after oldshadow is gone is an idempotent no-op.
: > "$T/record"
promote --retire oldshadow consumer \
  && grep -q 'already absent from rc/x86_64' "$T/out" \
  && grep -q 'already up to date' "$T/out" \
  && pass "repeating --retire when already absent is idempotent" || fail "idempotent --retire"

# Pure retire (0 promoted packages) works in both --dry-run --simulate-world and live publish.
recipe pureret '{"source": "local"}'
pub edge $(mkpkg pureret 1)
promote pureret && [[ "$(entries rc)" == *"pureret-1.0-1 "* ]] || fail "seed pureret"
rm -rf "$PKGBUILDS_DIR/pureret"
SIMRET="$T/sim-ret-root"; cp -r "$T/root" "$SIMRET"
cat > "$SIMRET/bin/simulate-world" <<EOF
#!/bin/bash
before="" after=""
while [[ \$# -gt 0 ]]; do
  case \$1 in
    --before-omarchy) before=\$2; shift 2 ;;
    --after-omarchy) after=\$2; shift 2 ;;
    *) shift ;;
  esac
done
tar -tf "\$before/omarchy.db.tar.zst" | grep -q '^pureret-1.0-1/' || exit 1
! tar -tf "\$after/omarchy.db.tar.zst" | grep -q '^pureret-1.0-1/' || exit 1
echo "sim-ok" > "$T/sim-ret-ran"
EOF
chmod +x "$SIMRET/bin/simulate-world"
rm -f "$T/sim-ret-ran"
"$SIMRET/bin/promote-channel" --remote "$REMOTE" --from edge --to rc --arch x86_64 --dry-run --simulate-world --retire pureret consumer >"$T/out" 2>&1 \
  && [[ -f "$T/sim-ret-ran" && "$(entries rc)" == *"pureret-1.0-1 "* ]] \
  && "$SIMRET/bin/promote-channel" --remote "$REMOTE" --from edge --to rc --arch x86_64 --simulate-world --retire pureret --record "$T/record" consumer >"$T/out" 2>&1 \
  && [[ "$(entries rc)" != *"pureret-"* ]] \
  && pass "pure --retire (0 promoted) runs world-sim in dry-run and publishes cleanly" || fail "pure --retire: $(cat "$T/out")"

# Promote + retire collision on a retired split pkgname whose live base has not been rebuilt yet.
recipe splitlive '{"source": "local"}'
d_sl="$T/src/splitlive-1"; mkdir -p "$d_sl"
cat > "$d_sl/PKGBUILD" <<'EOF'
pkgbase=splitlive
pkgname=(splitlive splitlive-drop)
pkgver=1.0
pkgrel=1
arch=(x86_64)
package_splitlive() { install -Dm644 /dev/null "$pkgdir/usr/share/splitlive"; }
package_splitlive-drop() { install -Dm644 /dev/null "$pkgdir/usr/share/splitlive-drop"; }
EOF
(
  cd "$d_sl"
  if (( EUID == 0 )); then
    chown -R fixture "$d_sl"
    runuser -u fixture -- env CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  else
    CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  fi
)
pub edge "$d_sl"/*.pkg.tar.zst
promote splitlive && [[ "$(entries rc)" == *"splitlive-drop-1.0-1 "* ]] || fail "seed splitlive"
sed -i 's/pkgname=splitlive/pkgname=(splitlive)/' "$PKGBUILDS_DIR/splitlive/PKGBUILD"
d_sl2="$T/src/splitlive-2"; mkdir -p "$d_sl2"
sed 's/pkgrel=1/pkgrel=2/' "$d_sl/PKGBUILD" > "$d_sl2/PKGBUILD"
(
  cd "$d_sl2"
  if (( EUID == 0 )); then
    chown -R fixture "$d_sl2"
    runuser -u fixture -- env CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  else
    CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  fi
)
pub edge "$d_sl2"/*.pkg.tar.zst
# Refuses retiring splitlive-drop while edge still serves it under active base splitlive,
# both when splitlive is promoted and when splitlive is excluded by packages filter.
! promote --retire splitlive-drop splitlive \
  && grep -q 'Refusing to retire splitlive-drop in rc/x86_64 while edge/x86_64 still serves it under active base splitlive' "$T/out" \
  && ! promote --retire splitlive-drop consumer \
  && grep -q 'Refusing to retire splitlive-drop in rc/x86_64 while edge/x86_64 still serves it under active base splitlive' "$T/out" \
  && pass "refuses retiring a split output while source still serves it under an active base" || fail "promote+retire split collision"

# Post-expansion eligibility: retiring oldbase is refused if another live recipe took over one of its destination split outputs.
recipe handover '{"source": "local"}'
d_ho="$T/src/handover-1"; mkdir -p "$d_ho"
cat > "$d_ho/PKGBUILD" <<'EOF'
pkgbase=handover
pkgname=(handover handover-taken)
pkgver=1.0
pkgrel=1
arch=(x86_64)
package_handover() { install -Dm644 /dev/null "$pkgdir/usr/share/handover"; }
package_handover-taken() { install -Dm644 /dev/null "$pkgdir/usr/share/handover-taken"; }
EOF
(
  cd "$d_ho"
  if (( EUID == 0 )); then
    chown -R fixture "$d_ho"
    runuser -u fixture -- env CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  else
    CARCH=x86_64 PKGEXT=.pkg.tar.zst makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  fi
)
pub edge "$d_ho"/*.pkg.tar.zst
promote handover && [[ "$(entries rc)" == *"handover-taken-1.0-1 "* ]] || fail "seed handover"
rm -rf "$PKGBUILDS_DIR/handover"
recipe newowner '{"source": "local"}' newowner x86_64
printf 'pkgbase=newowner\npkgname=(newowner handover-taken)\narch=(x86_64)\n' > "$PKGBUILDS_DIR/newowner/PKGBUILD"
! promote --retire handover consumer \
  && grep -q 'Refusing to retire handover-taken from rc/x86_64: a recipe on this checkout still publishes it there' "$T/out" \
  && [[ "$(entries rc)" == *"handover-taken-1.0-1 "* ]] \
  && pass "post-expansion eligibility refuses retiring a split output taken over by a live recipe" || fail "handover eligibility: $(cat "$T/out")"
