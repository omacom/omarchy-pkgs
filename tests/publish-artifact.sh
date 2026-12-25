#!/bin/bash
# Self-test for bin/publish-artifact against a local directory as the remote.
# Needs repo-add, gpg, rclone, bsdtar (run in the Arch builder/test container).
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
T=$(mktemp -d); chmod 755 "$T"; trap 'rm -rf "$T"' EXIT
REMOTE="$T/r2"; mkdir -p "$REMOTE"

# throwaway signing key
export GNUPGHOME="$T/g"; mkdir -m700 "$GNUPGHOME"
gpg --batch --quiet --passphrase "" --quick-gen-key 'Test <t@t>' ed25519 sign 0 2>/dev/null
export GPG_PRIVATE_KEY=$(gpg --batch --armor --export-secret-keys 'Test <t@t>') GPG_PASSPHRASE=""
unset GNUPGHOME

# minimal real packages via makepkg
mkpkg() { # [DEPENDS="dep ..."] mkpkg <name> <pkgrel> <arch> [payload]
  local d="$T/src/$1-$2${4:+-$4}"; mkdir -p "$d"; cd "$d"
  printf 'pkgname=%s\npkgver=1.0\npkgrel=%s\narch=(%s)\ndepends=(%s)\npackage(){ install -Dm644 /dev/null "$pkgdir/usr/share/%s-%s"; echo "%s" > "$pkgdir/usr/share/%s-%s"; }\n' "$1" "$2" "$3" "${DEPENDS:-}" "$1" "$2" "${4:-payload}" "$1" "$2" > PKGBUILD
  # CARCH so the PKGINFO records the requested arch (--ignorearch would
  # stamp the host's).
  # makepkg refuses to run as root (the CI test container does); build the
  # fixture as an unprivileged user in that case.
  if (( EUID == 0 )); then
    id -u fixture >/dev/null 2>&1 || useradd -m fixture
    chmod 755 "$T/src"; chown -R fixture "$d"
    runuser -u fixture -- env CARCH=$3 makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  else
    CARCH=$3 makepkg -f --nodeps --ignorearch >/dev/null 2>&1
  fi
  ls "$d"/*.pkg.tar.zst
}
if (( EUID == 0 )); then
  id -u fixture >/dev/null 2>&1 || useradd -m fixture
  mkdir -p "$T/src"; chmod 755 "$T/src"
fi
mkpkg alpha 1 any >"$T/p-A1" & p1=$!
mkpkg alpha 2 any >"$T/p-A2" & p2=$!
mkpkg beta 1 x86_64 >"$T/p-B1" & p3=$!
mkpkg gamma 1 aarch64 >"$T/p-C1" & p4=$!
for p in "$p1" "$p2" "$p3" "$p4"; do wait "$p"; done
A1=$(<"$T/p-A1"); A2=$(<"$T/p-A2"); B1=$(<"$T/p-B1"); C1=$(<"$T/p-C1")

pub() { "$ROOT/bin/publish-artifact" --remote "$REMOTE" --mirror edge --arch x86_64 "$@" >"$T/out" 2>&1; }
entries() { tar -tf "$REMOTE/edge/x86_64/omarchy.db.tar.zst" | grep '/$' | sort | tr '\n' ' '; }
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; cat "$T/out"; exit 1; }

# Fake rclone wrapper that fails `lsf` with a chosen exit code while delegating
# everything else to the real binary.
REAL_RCLONE=$(command -v rclone)
FAKEBIN="$T/fakebin"; mkdir -p "$FAKEBIN"
cat <<RCLONE_EOF > "$FAKEBIN/rclone"
#!/bin/bash
if [[ -n \${LOG_RCLONE:-} ]]; then
  printf '%s\n' "\$*" >> "\$LOG_RCLONE"
fi
if [[ \${1:-} == lsf && -n \${FAIL_LSF_RC:-} ]]; then
  [[ -n \${FAIL_LSF_STDOUT:-} ]] && printf '%s\n' "\$FAIL_LSF_STDOUT"
  echo "simulated rclone lsf failure (rc=\$FAIL_LSF_RC)" >&2
  exit "\$FAIL_LSF_RC"
fi
if [[ \${1:-} == lsf && -n \${STRIP_LSF_HASH:-} && " \$* " == *"--format shp"* ]]; then
  "$REAL_RCLONE" "\$@" | awk -F';' 'BEGIN{OFS=";"} {\$2=""; print}'
  exit "\${PIPESTATUS[0]}"
fi
if [[ \${1:-} == hashsum && -n \${STRIP_LSF_HASH:-} ]]; then
  printf '%32s  %s\n' '' "\$(basename "\${3:-}")"
  exit 0
fi
if [[ \${1:-} == copy && -n \${INJECT_DST:-} && " \$* " == *"\${INJECT_MATCH:-}"* ]]; then
  python3 -c 'import sys; b=bytearray(open(sys.argv[1],"rb").read()); b[-1]^=1; open(sys.argv[2],"wb").write(b)' "\$2/\$(basename "\$INJECT_DST")" "\$INJECT_DST"
fi
if [[ (\${1:-} == copy || \${1:-} == copyto) && -n \${FAIL_COPY_RC:-} && " \$* " == *"\${FAIL_COPY_MATCH:-}"* ]]; then
  echo "simulated rclone \${1} failure (rc=\$FAIL_COPY_RC)" >&2
  exit "\$FAIL_COPY_RC"
fi
exec "$REAL_RCLONE" "\$@"
RCLONE_EOF
chmod +x "$FAKEBIN/rclone"

# Brand-new channel must refuse to initialize without --init (both missing dir
# and existing empty dir).
if pub "$A1"; then fail "missing channel dir without --init should refuse"; else
  grep -q 'Failed to list' "$T/out" && [[ ! -e "$REMOTE/edge/x86_64/omarchy.db.tar.zst" ]] \
    && pass "missing channel directory refused without --init" || fail "missing dir reason"
fi

mkdir -p "$REMOTE/edge/x86_64"
if pub "$A1"; then fail "empty channel without --init should refuse"; else
  grep -q -- '--init' "$T/out" && [[ ! -e "$REMOTE/edge/x86_64/omarchy.db.tar.zst" ]] \
    && pass "empty channel without db refused without --init" || fail "empty channel reason"
fi

# Even with --init, a non-3 rclone lsf error (5xx/auth/network) must fail closed.
if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=5 pub --init "$A1"; then
  fail "rclone lsf failure should refuse even with --init"
else
  grep -q 'Failed to list' "$T/out" && grep -q 'simulated rclone lsf failure' "$T/out" \
    && [[ ! -e "$REMOTE/edge/x86_64/omarchy.db.tar.zst" ]] \
    && pass "rclone lsf error fails closed even with --init" || fail "lsf error with --init"
fi

# Partial database artifacts (e.g. surviving omarchy.db without omarchy.db.tar.zst)
# must be refused even with --init so a live index is never wiped.
touch "$REMOTE/edge/x86_64/omarchy.db"
if pub --init "$A1"; then
  fail "partial db artifacts should refuse even with --init"
else
  grep -q 'partial database artifacts' "$T/out" && [[ ! -e "$REMOTE/edge/x86_64/omarchy.db.tar.zst" ]] \
    && pass "--init refuses when partial database artifacts exist" || fail "partial db artifacts"
fi
rm "$REMOTE/edge/x86_64/omarchy.db"

# Real rclone S3/R2 backend behavior via a minimal local mock S3 server:
#   - 200 empty prefix: refused without --init
#   - 404 NoSuchBucket (rclone exit 3): refused EVEN with --init
#   - 500 InternalError (non-zero rclone exit): refused EVEN with --init
S3_MODE="$T/s3-mode"; echo empty > "$S3_MODE"
S3_PORT="$T/s3-port"
python3 - "$S3_MODE" "$S3_PORT" <<'S3_PY' &
import http.server, sys
mode_path, port_path = sys.argv[1], sys.argv[2]
class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        m = open(mode_path).read().strip()
        if m == "empty":
            body = b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/"><Name>omarchy-pkgs</Name><Prefix>edge/x86_64/</Prefix><KeyCount>0</KeyCount><MaxKeys>1000</MaxKeys><IsTruncated>false</IsTruncated></ListBucketResult>'
            self.send_response(200)
        elif m == "404":
            body = b"<Error><Code>NoSuchBucket</Code><Message>No such bucket</Message></Error>"
            self.send_response(404)
        else:
            body = b"<Error><Code>InternalError</Code><Message>Internal Error</Message></Error>"
            self.send_response(500)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
open(port_path, "w").write(str(srv.server_address[1]))
srv.serve_forever()
S3_PY
S3_PID=$!
trap 'kill "$S3_PID" 2>/dev/null || true; rm -rf "$T"' EXIT
for _ in $(seq 1 50); do [[ -s "$S3_PORT" ]] && break; sleep 0.05; done
[[ -s "$S3_PORT" ]] || fail "mock S3 server failed to start"
s3_pub() {
  RCLONE_CONFIG_S3T_TYPE=s3 RCLONE_CONFIG_S3T_PROVIDER=Cloudflare \
  RCLONE_CONFIG_S3T_NO_CHECK_BUCKET=true RCLONE_CONFIG_S3T_ENDPOINT="http://127.0.0.1:$(<"$S3_PORT")" \
  RCLONE_CONFIG_S3T_ACCESS_KEY_ID=t RCLONE_CONFIG_S3T_SECRET_ACCESS_KEY=t \
  RCLONE_RETRIES=1 RCLONE_LOW_LEVEL_RETRIES=1 \
    "$ROOT/bin/publish-artifact" --remote S3T:omarchy-pkgs --mirror edge --arch x86_64 "$@" >"$T/out" 2>&1
}
echo empty > "$S3_MODE"
if s3_pub "$A1"; then fail "S3 empty prefix without --init should refuse"; else
  grep -q -- '--init' "$T/out" && pass "S3 empty prefix refused without --init" || fail "S3 empty prefix"
fi
echo 404 > "$S3_MODE"
if s3_pub --init "$A1"; then fail "S3 NoSuchBucket (exit 3) should refuse even with --init"; else
  grep -q 'Failed to list' "$T/out" && grep -q 'rclone exited 3' "$T/out" \
    && pass "S3 NoSuchBucket (exit 3) fails closed even with --init" || fail "S3 404"
fi
echo 500 > "$S3_MODE"
if s3_pub --init "$A1"; then fail "S3 500 error should refuse even with --init"; else
  grep -q 'Failed to list' "$T/out" \
    && pass "S3 500 error fails closed even with --init" || fail "S3 500"
fi
kill "$S3_PID" 2>/dev/null || true

# Valid 0-entry omarchy.db.tar.zst is an initialized empty channel: live publish
# must succeed without --init (GNU tar exits 2 on --wildcards "*/desc" if not guarded).
tar --zstd -cf "$REMOTE/edge/x86_64/omarchy.db.tar.zst" -T /dev/null
tar --zstd -cf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" -T /dev/null
pub "$A1" && [[ "$(entries)" == "alpha-1.0-1/ " ]] \
  && pass "live publish succeeds into a valid empty db without --init" || fail "empty db publish"
rm -f "$REMOTE/edge/x86_64"/*
rmdir "$REMOTE/edge/x86_64"
pub --init "$A1" && [[ "$(entries)" == "alpha-1.0-1/ " ]] && [[ -f "$REMOTE/edge/x86_64/$(basename "$A1").sig" ]] \
  && pass "first publish with --init creates db with one entry and a signature" || fail "first publish"

sum_before=$(sha256sum "$REMOTE/edge/x86_64/$(basename "$A1")")
pub "$B1" && [[ "$(entries)" == "alpha-1.0-1/ beta-1.0-1/ " ]] && [[ "$(sha256sum "$REMOTE/edge/x86_64/$(basename "$A1")")" == "$sum_before" ]] \
  && pass "second package added incrementally; first file untouched" || fail "incremental add"

# No .old backup files from repo-add may be uploaded to the remote.
if compgen -G "$REMOTE/edge/x86_64/*.old" >/dev/null; then
  fail "repo-add .old backup files leaked to remote: $(ls "$REMOTE/edge/x86_64"/*.old)"
else
  [[ -f "$REMOTE/edge/x86_64/omarchy.db" && -f "$REMOTE/edge/x86_64/omarchy.files" ]] \
    && pass "incremental publish uploads db/files without .old backups" || fail "missing db/files aliases"
fi

# Missing, corrupt, or failed omarchy.files.tar.zst pull must fail closed instead
# of silently rebuilding omarchy.files with only the incoming package.
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
files_bak="$T/omarchy.files.tar.zst.bak"
cp "$REMOTE/edge/x86_64/omarchy.files.tar.zst" "$files_bak"

rm "$REMOTE/edge/x86_64/omarchy.files.tar.zst"
pub "$A2" && fail "missing omarchy.files.tar.zst should fail closed" || true
cp "$files_bak" "$REMOTE/edge/x86_64/omarchy.files.tar.zst"
grep -q 'Failed to pull omarchy.files.tar.zst' "$T/out" \
  && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "missing omarchy.files.tar.zst fails closed" || fail "missing files db reason"

printf 'corrupt archive\n' > "$REMOTE/edge/x86_64/omarchy.files.tar.zst"
pub "$A2" && fail "corrupt omarchy.files.tar.zst should fail closed" || true
cp "$files_bak" "$REMOTE/edge/x86_64/omarchy.files.tar.zst"
[[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "corrupt omarchy.files.tar.zst fails closed" || fail "corrupt files db"

PATH="$FAKEBIN:$PATH" FAIL_COPY_RC=1 FAIL_COPY_MATCH="/omarchy.files.tar.zst" pub "$A2" \
  && fail "rclone copy failure on db/files pull should fail closed" || true
grep -q 'simulated rclone copy failure' "$T/out" \
  && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "rclone copy failure on db/files pull fails closed" || fail "files copy failure"

# Transient rclone lsf error on a populated channel must fail closed and leave
# the existing database intact (both with and without --init).
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=1 pub "$A2"; then
  fail "rclone lsf error on live channel should fail closed"
else
  grep -q 'Failed to list' "$T/out" && grep -q 'simulated rclone lsf failure' "$T/out" \
    && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
    && [[ "$(entries)" == "alpha-1.0-1/ beta-1.0-1/ " ]] \
    && pass "rclone lsf error fails closed and preserves live db" || fail "live db lsf error"
fi
if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=5 pub --init "$A2"; then
  fail "rclone lsf error with --init on live channel should fail closed"
else
  grep -q 'Failed to list' "$T/out" \
    && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
    && [[ "$(entries)" == "alpha-1.0-1/ beta-1.0-1/ " ]] \
    && pass "rclone lsf error with --init preserves live db" || fail "live db lsf error with --init"
fi
if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=1 FAIL_LSF_STDOUT=omarchy.db.tar.zst pub "$A2"; then
  fail "failed rclone lsf that already emitted db name should still fail closed"
else
  grep -q 'Failed to list' "$T/out" \
    && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
    && pass "failed rclone lsf emitting db name before error still fails closed" || fail "partial stdout lsf error"
fi

pub "$A2" && [[ "$(entries)" == "alpha-1.0-2/ beta-1.0-1/ " ]] && [[ -f "$REMOTE/edge/x86_64/$(basename "$A1")" ]] \
  && pass "new pkgrel replaces the db entry, old file remains on remote" || fail "replace entry"

# Passing --init on a channel that already has a database preserves existing entries.
A2_check_entries=$(entries)
pub --init "$A2" && grep -q 'nothing published' "$T/out" && [[ "$(entries)" == "$A2_check_entries" ]] \
  && pass "--init on existing channel reads existing db instead of wiping it" || fail "--init on existing db"

# A channel only moves forward: the version it serves, or an older one, is
# never published again. A re-run of a slot that landed publishes nothing.
pub "$A2" && grep -q 'nothing published' "$T/out" && [[ "$(entries)" == "alpha-1.0-2/ beta-1.0-1/ " ]] \
  && pass "the version the channel serves is not published again" || fail "same version republished"
pub "$A1" && grep -q 'already serves alpha 1.0-2' "$T/out" && [[ "$(entries)" == "alpha-1.0-2/ beta-1.0-1/ " ]] \
  && pass "an older version never takes the channel backwards" || fail "older version published"

drop_alpha() {
  ( cd "$REMOTE/edge/x86_64" && repo-remove --quiet omarchy.db.tar.zst alpha >/dev/null 2>&1 && rm -f ./*.old )
  [[ "$(entries)" == "beta-1.0-1/ " ]] || fail "fixture: could not drop alpha from the db"
}

# Orphan repair: a file that reached the remote but whose db entry was lost
# (a concurrent publish overwrote the db) is fixed by publishing it again, and
# verifies + reuses the immutable remote .sig so %PGPSIG% matches it byte-for-byte.
drop_alpha
a2_sig="$REMOTE/edge/x86_64/$(basename "$A2").sig"
# Replace remote .sig with a distinct valid signature from the same key so
# reusing vs re-signing is observable and deterministic.
GNUPGHOME="$T/g" gpg --batch --yes --pinentry-mode loopback --passphrase "" \
  --set-notation test@omarchy=orig --detach-sign --no-armor -o "$a2_sig" "$A2"
cp "$a2_sig" "$T/a2.sig.orig"
pub "$A2" \
  && grep -q 'identical bytes' "$T/out" && grep -q 'reused existing signature' "$T/out" \
  && [[ "$(entries)" == "alpha-1.0-2/ beta-1.0-1/ " ]] && cmp -s "$a2_sig" "$T/a2.sig.orig" \
  || fail "orphan repair"
pgpsig=$(tar -xO --zstd -f "$REMOTE/edge/x86_64/omarchy.db.tar.zst" alpha-1.0-2/desc \
  | awk '/^%PGPSIG%$/{getline; print; exit}')
[[ -n "$pgpsig" ]] && cmp -s "$a2_sig" <(base64 -d <<<"$pgpsig") \
  && pass "orphaned file regains its db entry with %PGPSIG% matching remote .sig" || fail "orphan %PGPSIG% drift"

# A corrupt/unverifiable remote .sig on an orphan retry must fail closed.
drop_alpha
printf 'not a valid signature\n' > "$a2_sig"
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
pub "$A2" && fail "corrupt remote .sig on orphan retry should fail closed" || true
cp "$T/a2.sig.orig" "$a2_sig"
grep -q 'does not verify' "$T/out" \
  && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "corrupt remote .sig on orphan retry fails closed" || fail "corrupt remote sig"

# A same-size sidecar appearing after the initial listing with different bytes
# must fail the checksum check before any metadata upload is attempted.
rm "$a2_sig"
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
: > "$T/rclone.log"
PATH="$FAKEBIN:$PATH" LOG_RCLONE="$T/rclone.log" INJECT_MATCH="*.pkg.tar.*.sig" INJECT_DST="$a2_sig" pub "$A2" \
  && fail "concurrent sidecar with different bytes should fail closed" || true
grep -q 'Remote checksum mismatch' "$T/out" \
  && ! grep -q '^copyto ' "$T/rclone.log" \
  && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "concurrent same-size sidecar mismatch fails checksum before metadata upload" || fail "sidecar mismatch"

# Orphaned package whose .sig never uploaded is signed fresh and uploaded.
rm "$a2_sig"
pub "$A2" && grep -q 'identical bytes' "$T/out" && grep -q 'signed alpha-1.0-2' "$T/out" \
  && [[ -f "$a2_sig" ]] \
  && pass "orphaned package without remote .sig signs and uploads fresh .sig" || fail "orphan missing sig"

# Different bytes under an existing name: refused. Build alpha-2 again with
# a different payload (makepkg is reproducible, so the content must change).
A2b=$(mkpkg alpha 2 any different-payload)
[[ "$(md5sum < "$A2")" != "$(md5sum < "$A2b")" ]] || { echo "fixture: rebuilt package is byte-identical, cannot test"; exit 1; }
sum_before=$(sha256sum < "$REMOTE/edge/x86_64/$(basename "$A2")")
pub "$A2b" && grep -q 'nothing published' "$T/out" && [[ "$(sha256sum < "$REMOTE/edge/x86_64/$(basename "$A2")")" == "$sum_before" ]] \
  && pass "a rebuild of the served version is skipped, the published file untouched" || fail "served version rebuilt"
drop_alpha
if pub "$A2b"; then fail "different bytes under same filename should refuse"; else grep -q 'DIFFERENT bytes' "$T/out" && pass "different bytes under an existing name refused" || fail "wrong refusal reason"; fi
pub "$A2" || fail "fixture: could not restore alpha"

if pub "$C1"; then fail "aarch64 package into x86_64 should refuse"; else grep -q 'publishing to x86_64' "$T/out" && pass "wrong-arch package refused" || fail "wrong-arch reason"; fi

cp "$B1" "$T/renamed-1.0-1-x86_64.pkg.tar.zst"
if pub "$T/renamed-1.0-1-x86_64.pkg.tar.zst"; then fail "filename/PKGINFO mismatch should refuse"; else grep -q 'does not match PKGINFO' "$T/out" && pass "filename must match PKGINFO" || fail "mismatch reason"; fi

A3=$(mkpkg alpha 3 any); D1=$(mkpkg delta 1 any)
# A same-size different-byte package appearing after initial listing must fail
# the checksum check before any metadata upload is attempted.
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
: > "$T/rclone.log"
PATH="$FAKEBIN:$PATH" LOG_RCLONE="$T/rclone.log" INJECT_MATCH="- *.sig" INJECT_DST="$REMOTE/edge/x86_64/$(basename "$D1")" pub "$D1" \
  && fail "concurrent package collision should fail closed" || true
rm -f "$REMOTE/edge/x86_64/$(basename "$D1")" "$REMOTE/edge/x86_64/$(basename "$D1").sig"
grep -q 'Remote checksum mismatch' "$T/out" \
  && ! grep -q '^copyto ' "$T/rclone.log" \
  && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "concurrent same-size package collision fails checksum before metadata upload" || fail "pkg collision"

# When remote lsf omits MD5 (e.g. S3 multipart upload), streaming fallback still catches mismatch.
: > "$T/rclone.log"
PATH="$FAKEBIN:$PATH" LOG_RCLONE="$T/rclone.log" STRIP_LSF_HASH=1 INJECT_MATCH="- *.sig" INJECT_DST="$REMOTE/edge/x86_64/$(basename "$D1")" pub "$D1" \
  && fail "empty-hash fallback should still catch package mismatch" || true
rm -f "$REMOTE/edge/x86_64/$(basename "$D1")" "$REMOTE/edge/x86_64/$(basename "$D1").sig"
grep -q 'Remote checksum mismatch' "$T/out" && grep -q '^cat ' "$T/rclone.log" \
  && ! grep -q '^copyto ' "$T/rclone.log" \
  && pass "empty-hash fallback verifies via rclone cat and fails closed on mismatch" || fail "empty-hash fallback"

# Empty-hash fallback also succeeds on orphan retry when remote bytes match.
drop_alpha
: > "$T/rclone.log"
PATH="$FAKEBIN:$PATH" LOG_RCLONE="$T/rclone.log" STRIP_LSF_HASH=1 pub "$A2" \
  && grep -q 'identical bytes' "$T/out" && grep -q '^cat ' "$T/rclone.log" \
  && [[ "$(entries)" == "alpha-1.0-2/ beta-1.0-1/ " ]] \
  && pass "empty-hash fallback succeeds on matching orphan retry" || fail "empty-hash orphan ok"

# Failed unpublish of beta (files landed, db.tar.zst failed) followed by an unrelated
# publish of delta must refuse to commit mismatched db and files indexes.
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
cp "$REMOTE/edge/x86_64/omarchy.files.tar.zst" "$T/files.pre-unpub"
cp "$REMOTE/edge/x86_64/omarchy.files" "$T/files.alias.pre-unpub"
cp "$REMOTE/edge/x86_64/omarchy.db" "$T/db.alias.pre-unpub"
PATH="$FAKEBIN:$PATH" FAIL_COPY_RC=1 FAIL_COPY_MATCH="/omarchy.db.tar.zst --s3-no-head --checksum" \
  "$ROOT/bin/unpublish-packages" --remote "$REMOTE" --mirror edge --arch x86_64 beta >"$T/out" 2>&1 \
  && fail "fixture: simulated partial unpublish should fail" || true
: > "$T/rclone.log"
PATH="$FAKEBIN:$PATH" LOG_RCLONE="$T/rclone.log" pub "$D1" \
  && fail "unrelated publish over diverged db/files should fail closed" || true
cp "$T/files.pre-unpub" "$REMOTE/edge/x86_64/omarchy.files.tar.zst"
cp "$T/files.alias.pre-unpub" "$REMOTE/edge/x86_64/omarchy.files"
cp "$T/db.alias.pre-unpub" "$REMOTE/edge/x86_64/omarchy.db"
rm -f "$REMOTE/edge/x86_64/$(basename "$D1")" "$REMOTE/edge/x86_64/$(basename "$D1").sig"
grep -q 'entries diverge' "$T/out" && ! grep -q '^copyto ' "$T/rclone.log" \
  && [[ ! -e "$REMOTE/edge/x86_64/$(basename "$D1")" ]] \
  && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "unrelated publish refuses to commit diverged db/files after partial unpublish" || fail "diverged index publish"

# Simulate mid-upload failure after omarchy.files.tar.zst, omarchy.files, and omarchy.db
# land, failing on omarchy.db.tar.zst (the commit point): retry must succeed and
# leave omarchy.files.tar.zst with exact flat paths (no nested pkg/pkg/ dirs).
PATH="$FAKEBIN:$PATH" FAIL_COPY_RC=1 FAIL_COPY_MATCH="/omarchy.db.tar.zst --s3-no-head --checksum" pub "$A1" "$A3" "$D1" \
  && fail "failed omarchy.db.tar.zst upload should fail closed" || true
[[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  || fail "omarchy.db.tar.zst changed despite simulated failure"
[[ "$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | grep '/$' | sort | tr '\n' ' ')" == "alpha-1.0-3/ beta-1.0-1/ delta-1.0-1/ " ]] \
  || fail "fixture: expected omarchy.files.tar.zst to have landed before db failure"

: > "$T/rclone.log"
PATH="$FAKEBIN:$PATH" LOG_RCLONE="$T/rclone.log" pub "$A1" "$A3" "$D1" \
  && [[ "$(entries)" == "alpha-1.0-3/ beta-1.0-1/ delta-1.0-1/ " ]] \
  && cmp -s "$REMOTE/edge/x86_64/omarchy.db" "$REMOTE/edge/x86_64/omarchy.db.tar.zst" \
  && cmp -s "$REMOTE/edge/x86_64/omarchy.files" "$REMOTE/edge/x86_64/omarchy.files.tar.zst" \
  && [[ "$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | sort | tr '\n' ' ')" == "alpha-1.0-3/ alpha-1.0-3/desc alpha-1.0-3/files beta-1.0-1/ beta-1.0-1/desc beta-1.0-1/files delta-1.0-1/ delta-1.0-1/desc delta-1.0-1/files " ]] \
  && pass "mixed-generation retry heals cleanly without nested files entries" || fail "mixed publish: $(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | sort | tr '\n' ' ')"

# Upload ordering: pkg -> .sig -> lsf -> files.tar.zst -> files -> db -> db.tar.zst last.
pkg_line=$(grep -Fn -- '--filter - *.sig --filter + *.pkg.tar.*' "$T/rclone.log" | cut -d: -f1 | head -n1)
sig_line=$(grep -Fn -- '--filter + *.pkg.tar.*.sig' "$T/rclone.log" | cut -d: -f1 | head -n1)
lsf_line=$(grep -n '^lsf --format shp ' "$T/rclone.log" | cut -d: -f1 | tail -n1)
ftz_line=$(grep -Fn -- '/omarchy.files.tar.zst --s3-no-head --checksum' "$T/rclone.log" | cut -d: -f1 | tail -n1)
fal_line=$(grep -Fn -- '/omarchy.files --s3-no-head --checksum' "$T/rclone.log" | cut -d: -f1 | tail -n1)
dal_line=$(grep -Fn -- '/omarchy.db --s3-no-head --checksum' "$T/rclone.log" | cut -d: -f1 | tail -n1)
dtz_line=$(grep -Fn -- '/omarchy.db.tar.zst --s3-no-head --checksum' "$T/rclone.log" | cut -d: -f1 | tail -n1)
[[ -n "$pkg_line" && -n "$sig_line" && -n "$lsf_line" && -n "$ftz_line" && -n "$fal_line" && -n "$dal_line" && -n "$dtz_line" ]] \
  && (( pkg_line < sig_line && sig_line < lsf_line && lsf_line < ftz_line && ftz_line < fal_line && fal_line < dal_line && dal_line < dtz_line )) \
  && pass "upload order puts packages, signatures, files, and db alias before db.tar.zst" || fail "upload order: $(cat "$T/rclone.log")"

! compgen -G "$REMOTE/edge/x86_64/*.old" >/dev/null \
  && pass "no .old files left on remote after publish" || fail ".old files present on remote"

# Strict .PKGINFO validation: accept all standard makepkg fields (including
# multi-valued keys, UTF-8 metadata, and UTF-8 payload paths) and refuse
# malformed, missing, duplicate, or non-regular .PKGINFO metadata before
# contacting the remote or repo-add.
mkfullpkg() {
  local d="$T/src/epsilon-1"
  mkdir -p "$d"
  cat > "$d/PKGBUILD" <<'EOF'
pkgname=epsilon
pkgver=1.0
pkgrel=1
pkgdesc='Full metadata test — テスト'
url='https://example.com/?a=1'
arch=(x86_64)
license=('MIT' 'Apache-2.0')
groups=('grp1' 'grp2')
depends=('bash>=5.0')
optdepends=('jq: json helper')
makedepends=('git')
checkdepends=('shunit2')
conflicts=('old-epsilon')
provides=('epsilon-virtual=1.0')
replaces=('legacy-epsilon')
backup=('etc/epsilon.conf')
package() {
  install -Dm644 /dev/null "$pkgdir/etc/epsilon.conf"
  install -Dm644 /dev/null "$pkgdir/usr/share/$(printf '%0100d-café' 0)"
}
EOF
  (
    cd "$d"
    if (( EUID == 0 )); then
      chown -R fixture "$d"
      runuser -u fixture -- env LC_ALL=C.UTF-8 CARCH=x86_64 makepkg -f --nodeps --ignorearch >/dev/null 2>&1
    else
      LC_ALL=C.UTF-8 CARCH=x86_64 makepkg -f --nodeps --ignorearch >/dev/null 2>&1
    fi
  )
  printf '%s\n' "$d"/epsilon-1.0-1-x86_64.pkg.tar.zst
}
E1=$(mkfullpkg)
base_pkginfo=$(LC_ALL=C.UTF-8 bsdtar -xOqf "$E1" .PKGINFO)

repack_stage="$T/repack-epsilon"
mkdir -p "$repack_stage"
LC_ALL=C.UTF-8 bsdtar -xf "$E1" -C "$repack_stage"

repack_pkginfo() {
  local out="$1"
  cat > "$repack_stage/.PKGINFO"
  ( cd "$repack_stage" && LC_ALL=C.UTF-8 bsdtar --zstd -cf "$out" .BUILDINFO .MTREE .PKGINFO etc usr )
}

expect_bad_pkginfo() {
  local label="$1" pkg="$2" reason="$3"
  : > "$T/rclone.log"
  if PATH="$FAKEBIN:$PATH" LOG_RCLONE="$T/rclone.log" pub "$pkg"; then
    fail "$label should be refused"
  fi
  if grep -qF 'Malformed .PKGINFO' "$T/out" \
    && grep -qF "$reason" "$T/out" \
    && [[ ! -s "$T/rclone.log" ]]; then
    pass "$label"
  else
    fail "$label (expected '$reason', rclone.log=$(cat "$T/rclone.log"))"
  fi
}

bad_pkg="$T/epsilon-1.0-1-x86_64.pkg.tar.zst"
printf '%s\ncustomfield = value\n' "$base_pkginfo" | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "unknown .PKGINFO key refused before remote access" "$bad_pkg" "Unknown .PKGINFO key 'customfield'"

printf '%s\nurl=https://example.com\n' "$base_pkginfo" | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "malformed .PKGINFO line refused before remote access" "$bad_pkg" "Malformed .PKGINFO line"

sentinel="$T/pkginfo-key-sentinel"
rm -f "$sentinel"
printf '%s\n%s\n' "$base_pkginfo" "x[\$(>\"$sentinel\")] = 1" | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "bracketed .PKGINFO key name refused before remote access" "$bad_pkg" "Malformed .PKGINFO line"
if [[ -e "$sentinel" ]]; then
  fail "bracketed .PKGINFO key check failed"
fi

printf '%s\n\n' "$base_pkginfo" | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "blank line in .PKGINFO refused before remote access" "$bad_pkg" "Malformed .PKGINFO line"

printf '%s\npkgbase = other\n' "$base_pkginfo" | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "duplicate single-valued .PKGINFO key refused before remote access" "$bad_pkg" "Duplicate .PKGINFO key 'pkgbase'"

printf '%s\n' "$base_pkginfo" | grep -v '^pkgbase = ' | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "missing single-valued .PKGINFO key refused before remote access" "$bad_pkg" "Missing .PKGINFO key 'pkgbase'"

printf '%s\ndepend = \n' "$base_pkginfo" | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "empty repeatable .PKGINFO value refused before remote access" "$bad_pkg" "Empty .PKGINFO value for 'depend'"

printf '%s\ndepend = =\n' "$base_pkginfo" | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "equals-only repeatable .PKGINFO value refused before remote access" "$bad_pkg" "Empty .PKGINFO value for 'depend'"

printf '%s\nlicense = %%NAME%%\n' "$base_pkginfo" | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "database marker in .PKGINFO value refused before remote access" "$bad_pkg" "Reserved database marker in .PKGINFO"

printf '%s\nlicense = %%NAME%%=\n' "$base_pkginfo" | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "database marker with trailing equals refused before remote access" "$bad_pkg" "Reserved database marker in .PKGINFO"

{ printf '%s\n' "$base_pkginfo"; printf 'depend = foo\0bar\n'; } | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "control character in .PKGINFO refused before remote access" "$bad_pkg" "Invalid control character in .PKGINFO"

printf '%s\n' "$base_pkginfo" | sed 's/^pkgname = .*/pkgname = -bad/' | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "invalid .PKGINFO pkgname refused before remote access" "$bad_pkg" "Invalid .PKGINFO pkgname"

printf '%s\n' "$base_pkginfo" | sed 's/^pkgver = .*/pkgver = 1.0-1.2.3/' | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "invalid .PKGINFO pkgver refused before remote access" "$bad_pkg" "Invalid .PKGINFO pkgver"

printf '%s\n' "$base_pkginfo" | sed 's/^pkgver = .*/pkgver = 1.0<2-1/' | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "comparison operator in .PKGINFO pkgver refused before remote access" "$bad_pkg" "Invalid .PKGINFO pkgver"

printf '%s\n' "$base_pkginfo" | sed 's/^size = .*/size = 9223372036854775808/' | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "out-of-range .PKGINFO size refused before remote access" "$bad_pkg" "Invalid .PKGINFO size"

{ printf '%s\n' "$base_pkginfo"; printf 'depend = '; printf '%*s\n' 524288 '' | tr ' ' a; } | repack_pkginfo "$bad_pkg"
expect_bad_pkginfo "overlong .PKGINFO line refused before remote access" "$bad_pkg" "Overlong .PKGINFO line"

dup_stage="$T/dup-pkginfo"
rm -rf "$dup_stage"
mkdir -p "$dup_stage"
LC_ALL=C.UTF-8 bsdtar -xf "$E1" -C "$dup_stage"
tar -cf "$T/dup.tar" -C "$dup_stage" .BUILDINFO .MTREE .PKGINFO etc usr
tar -rf "$T/dup.tar" -C "$dup_stage" .PKGINFO
zstd -q -f "$T/dup.tar" -o "$bad_pkg"
expect_bad_pkginfo "duplicate .PKGINFO archive member refused before remote access" "$bad_pkg" "Malformed .PKGINFO"

ln "$dup_stage/.PKGINFO" "$dup_stage/.PKGINFO.copy"
tar -cf "$T/hl.tar" -C "$dup_stage" .BUILDINFO .MTREE .PKGINFO.copy .PKGINFO etc usr
zstd -q -f "$T/hl.tar" -o "$bad_pkg"
expect_bad_pkginfo "hardlink .PKGINFO archive member refused before remote access" "$bad_pkg" "Malformed .PKGINFO"

desc_stage="$T/desc-pkginfo"
rm -rf "$desc_stage"
mkdir -p "$desc_stage/.PKGINFO"
printf '%s\n' "$base_pkginfo" > "$desc_stage/.PKGINFO/ .PKGINFO"
( cd "$desc_stage" && bsdtar --zstd -cf "$bad_pkg" ".PKGINFO/ .PKGINFO" )
expect_bad_pkginfo "nested .PKGINFO descendant refused before remote access" "$bad_pkg" "Malformed .PKGINFO"

# Prove a repack without xdata or a trailing newline passes (matching repo-add)
# and keeps all metadata and UTF-8 paths intact in the database, and real
# makepkg E1 passes too.
printf '%s' "$(grep -v '^xdata = ' <<<"$base_pkginfo")" | repack_pkginfo "$bad_pkg"
if LC_ALL=C.UTF-8 pub "$bad_pkg" && [[ "$(entries)" == "alpha-1.0-3/ beta-1.0-1/ delta-1.0-1/ epsilon-1.0-1/ " ]]; then
  eps_desc=$(tar -xO --zstd -f "$REMOTE/edge/x86_64/omarchy.db.tar.zst" epsilon-1.0-1/desc)
  eps_files=$(LC_ALL=C.UTF-8 tar -xO --zstd -f "$REMOTE/edge/x86_64/omarchy.files.tar.zst" epsilon-1.0-1/files)
  if grep -qF 'Full metadata test — テスト' <<<"$eps_desc" \
    && grep -qF 'https://example.com/?a=1' <<<"$eps_desc" \
    && grep -qF 'Apache-2.0' <<<"$eps_desc" \
    && grep -qF 'grp2' <<<"$eps_desc" \
    && grep -qF 'bash>=5.0' <<<"$eps_desc" \
    && grep -qF 'jq: json helper' <<<"$eps_desc" \
    && grep -qF 'epsilon-virtual=1.0' <<<"$eps_desc" \
    && grep -qF 'shunit2' <<<"$eps_desc" \
    && grep -Fxq "usr/share/$(printf '%0100d-café' 0)" <<<"$eps_files" \
    && LC_ALL=C.UTF-8 pub "$E1" && grep -qF 'nothing published' "$T/out"; then
    pass "valid .PKGINFO with all makepkg fields and UTF-8 accepted"
  else
    fail "epsilon desc metadata check: $eps_desc"
  fi
else
  fail "valid full-metadata package publish"
fi

# Stale <pkgbase>-debug pruning: when a recipe stops producing a -debug split
# package, publishing a newer version removes the older <pkgbase>-debug entry
# from both omarchy.db.tar.zst and omarchy.files.tar.zst.
mksplitpkg() { # mksplitpkg <base> <pkgrel> <with_debug: 0|1>
  local base=$1 rel=$2 dbg=$3 d="$T/src/$1-$2-dbg$3"
  mkdir -p "$d"
  if (( dbg )); then
    cat > "$d/PKGBUILD" <<EOF
pkgbase=$base
pkgname=($base $base-debug)
pkgver=1.0
pkgrel=$rel
arch=(x86_64)
package_$base() { install -Dm644 /dev/null "\$pkgdir/usr/share/$base-$rel"; }
package_$base-debug() { install -Dm644 /dev/null "\$pkgdir/usr/lib/debug/$base-$rel"; }
EOF
  else
    cat > "$d/PKGBUILD" <<EOF
pkgbase=$base
pkgname=($base)
pkgver=1.0
pkgrel=$rel
arch=(x86_64)
package() { install -Dm644 /dev/null "\$pkgdir/usr/share/$base-$rel"; }
EOF
  fi
  (
    cd "$d"
    if (( EUID == 0 )); then
      chown -R fixture "$d"
      runuser -u fixture -- env CARCH=x86_64 makepkg -f --nodeps --ignorearch >/dev/null 2>&1
    else
      CARCH=x86_64 makepkg -f --nodeps --ignorearch >/dev/null 2>&1
    fi
  )
  ls "$d"/*.pkg.tar.zst
}
mapfile -t Z1 < <(mksplitpkg zeta 1 1)
Z2=$(mksplitpkg zeta 2 0)
Z1_DBG=$(printf '%s\n' "${Z1[@]}" | grep '/zeta-debug-')
pub "${Z1[@]}" && [[ "$(entries)" == *"zeta-1.0-1/ zeta-debug-1.0-1/ "* ]] \
  || fail "fixture: initial split publish with -debug"

# Retry after omarchy.files.tar.zst lands and omarchy.db.tar.zst fails during
# an upgrade + stale-debug prune heals cleanly.
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
PATH="$FAKEBIN:$PATH" FAIL_COPY_RC=1 FAIL_COPY_MATCH="/omarchy.db.tar.zst --s3-no-head --checksum" pub "$Z2" \
  && fail "simulated db.tar.zst failure during stale-debug prune should fail" || true
[[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  || fail "fixture: omarchy.db.tar.zst changed despite simulated failure"
files_mid=$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | grep '/$' | sort | tr '\n' ' ')
[[ "$files_mid" == *"zeta-1.0-2/ "* && "$files_mid" != *"zeta-debug-"* ]] \
  || fail "fixture: expected omarchy.files.tar.zst to have upgraded zeta and dropped zeta-debug: $files_mid"
pub "$Z2" \
  && [[ "$(entries)" == *"zeta-1.0-2/ "* ]] \
  && [[ "$(entries)" != *"zeta-debug-"* ]] \
  && [[ "$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | grep '/$' | sort | tr '\n' ' ')" == "$(entries)" ]] \
  && pass "upgrade without -debug prunes stale <pkgbase>-debug (including retry)" || fail "upgrade stale-debug prune"

# Replaying an older build that still includes -debug must not resurrect the
# pruned -debug package behind the newer base.
pub "${Z1[@]}" && grep -q 'nothing published' "$T/out" \
  && [[ "$(entries)" == *"zeta-1.0-2/ "* ]] \
  && [[ "$(entries)" != *"zeta-debug-"* ]] \
  && pass "replaying older build with -debug does not resurrect pruned -debug" || fail "replay resurrected -debug"

# Partial publish of v2-with-debug (omarchy.files.tar.zst lands, omarchy.db.tar.zst
# fails) followed by v3-without-debug must strip the orphaned v2-debug entry from
# omarchy.files.tar.zst and leave db and files aligned without -debug.
mapfile -t K1 < <(mksplitpkg kappa 1 1)
mapfile -t K2 < <(mksplitpkg kappa 2 1)
K3=$(mksplitpkg kappa 3 0)
pub "${K1[@]}" && [[ "$(entries)" == *"kappa-1.0-1/ kappa-debug-1.0-1/ "* ]] \
  || fail "fixture: kappa v1 split publish"
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
PATH="$FAKEBIN:$PATH" FAIL_COPY_RC=1 FAIL_COPY_MATCH="/omarchy.db.tar.zst --s3-no-head --checksum" pub "${K2[@]}" \
  && fail "simulated db.tar.zst failure for kappa v2 should fail" || true
[[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  || fail "fixture: kappa v2 mutated omarchy.db.tar.zst"
files_mid=$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | grep '/$' | sort | tr '\n' ' ')
[[ "$files_mid" == *"kappa-1.0-2/ kappa-debug-1.0-2/ "* ]] \
  || fail "fixture: expected kappa v2 in omarchy.files.tar.zst: $files_mid"
pub "$K3" \
  && [[ "$(entries)" == *"kappa-1.0-3/ "* ]] \
  && [[ "$(entries)" != *"kappa-debug-"* ]] \
  && [[ "$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | grep '/$' | sort | tr '\n' ' ')" == "$(entries)" ]] \
  && pass "v3 without -debug heals partial v2-with-debug in omarchy.files.tar.zst" || fail "partial v2-debug recovery"

# Existing live orphan: channel already serves zeta 1.0-2, but an older
# zeta-debug 1.0-1 was left behind by an earlier publish. Re-publishing zeta
# 1.0-2 prunes zeta-debug 1.0-1 without re-uploading zeta 1.0-2.
( cd "$REMOTE/edge/x86_64" \
    && repo-add --quiet --include-sigs omarchy.db.tar.zst "$(basename "$Z1_DBG")" \
    && cp --remove-destination omarchy.db.tar.zst omarchy.db \
    && cp --remove-destination omarchy.files.tar.zst omarchy.files \
    && rm -f ./*.old )
[[ "$(entries)" == *"zeta-1.0-2/ zeta-debug-1.0-1/ "* ]] || fail "fixture: re-inject stale zeta-debug"
: > "$T/rclone.log"
PATH="$FAKEBIN:$PATH" LOG_RCLONE="$T/rclone.log" pub "$Z2" \
  && [[ "$(entries)" == *"zeta-1.0-2/ "* ]] \
  && [[ "$(entries)" != *"zeta-debug-"* ]] \
  && [[ "$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | grep '/$' | sort | tr '\n' ' ')" == "$(entries)" ]] \
  && ! grep -qF -- '--filter + *.pkg.tar.*' "$T/rclone.log" \
  && pass "prune-only pass removes stale -debug when base is already current" || fail "prune-only stale-debug"
pub "$Z2" && grep -q 'nothing published' "$T/out" \
  && pass "second pass after prune-only is a no-op" || fail "post-prune no-op"

# Matching-version -debug is never pruned when publishing the base alone.
mapfile -t T1 < <(mksplitpkg theta 1 1)
T1_MAIN=$(printf '%s\n' "${T1[@]}" | grep '/theta-1\.0-')
pub "${T1[@]}" && [[ "$(entries)" == *"theta-1.0-1/ theta-debug-1.0-1/ "* ]] \
  || fail "fixture: theta split publish"
pub "$T1_MAIN" && grep -q 'nothing published' "$T/out" \
  && [[ "$(entries)" == *"theta-1.0-1/ theta-debug-1.0-1/ "* ]] \
  && pass "matching-version -debug is preserved" || fail "matching-version -debug pruned"

# Standalone package named <other>-debug (its own pkgbase) is never pruned when
# <other> upgrades.
I1=$(mkpkg iota 1 x86_64)
I1_DBG=$(mkpkg iota-debug 1 x86_64)
I2=$(mkpkg iota 2 x86_64)
pub "$I1" "$I1_DBG" && [[ "$(entries)" == *"iota-1.0-1/ iota-debug-1.0-1/ "* ]] \
  || fail "fixture: standalone iota-debug publish"
pub "$I2" && [[ "$(entries)" == *"iota-1.0-2/ iota-debug-1.0-1/ "* ]] \
  && pass "standalone <name>-debug with different pkgbase is preserved" || fail "standalone -debug pruned"

# A package pinning a version of something the channel serves needs that
# version in the channel, or pacman quietly takes Arch's build instead.
P1=$(mkpkg pindep 1 x86_64); P2=$(mkpkg pindep 2 x86_64)
Q1=$(DEPENDS="'pindep=1.0-2'" mkpkg pinner 1 x86_64)
R1=$(DEPENDS="'pindep=1.0' 'glibc>=2'" mkpkg pinloose 1 x86_64)
pub "$P1" || fail "fixture: pindep 1"
before=$(entries)
! pub "$Q1" && grep -q 'pinner 1.0-1 depends on pindep=1.0-2, but edge/x86_64 serves pindep 1.0-1' "$T/out" \
  && [[ "$(entries)" == "$before" ]] && ! ls "$REMOTE/edge/x86_64/" | grep -q '^pinner-' \
  && pass "a pin the channel does not serve is refused before anything uploads" || fail "unserved pin published"
pub "$P2" "$Q1" && [[ "$(entries)" == *"pindep-1.0-2/ pinner-1.0-1/ "* ]] \
  && pass "a pin published in the same run is accepted" || fail "pin with its dependency refused"
pub "$R1" && [[ "$(entries)" == *"pinloose-1.0-1/ "* ]] \
  && pass "a pin without pkgrel matches any pkgrel; unserved names are Arch's" || fail "pkgrel-less pin refused"

# db must verify: each package's signature checks
( cd "$REMOTE/edge/x86_64" && for f in *.pkg.tar.zst; do GNUPGHOME="$T/g" gpg --batch --quiet --verify "$f.sig" "$f" 2>/dev/null || { echo "FAIL: signature $f"; exit 1; }; done ) && pass "all signatures verify"

# --simulate-world runs bin/simulate-world before uploading and refuses on failure.
SIMROOT="$T/sim-pub-root"; mkdir -p "$SIMROOT/bin"
cp -r "$ROOT/helpers" "$SIMROOT/"
cp "$ROOT/bin/publish-artifact" "$SIMROOT/bin/"
printf '#!/bin/bash\nprintf "%%s\n" "$*" > "%s/sim-args"\nexit 1\n' "$T" > "$SIMROOT/bin/simulate-world"
chmod +x "$SIMROOT/bin/simulate-world"
S1=$(mkpkg simfail 1 x86_64)
before=$(entries)
! "$SIMROOT/bin/publish-artifact" --remote "$REMOTE" --simulate-world --mirror edge --arch x86_64 "$S1" >"$T/out" 2>&1 \
  && grep -q 'Refusing upload: world simulation failed' "$T/out" \
  && grep -q -- '--allow-pending-rebuilds' "$T/sim-args" \
  && [[ "$(entries)" == "$before" ]] && ! ls "$REMOTE/edge/x86_64/" | grep -q '^simfail-' \
  && pass "--simulate-world failure refuses upload and leaves channel untouched" || fail "--simulate-world refusal"
