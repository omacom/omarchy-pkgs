#!/bin/bash
# Self-test for bin/unpublish-packages against a local directory as the remote.
# Needs repo-add, repo-remove, gpg, rclone, bsdtar (run in the Arch test container).
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
T=$(mktemp -d); chmod 755 "$T"; trap 'rm -rf "$T"' EXIT
: > "$T/rclone.conf"
export RCLONE_CONFIG="$T/rclone.conf"
REMOTE="$T/r2"; mkdir -p "$REMOTE"

# throwaway signing key (for bootstrapping via publish-artifact)
export GNUPGHOME="$T/g"; mkdir -m700 "$GNUPGHOME"
gpg --batch --quiet --passphrase "" --quick-gen-key 'Test <t@t>' ed25519 sign 0 2>/dev/null
export GPG_PRIVATE_KEY=$(gpg --batch --armor --export-secret-keys 'Test <t@t>') GPG_PASSPHRASE=""
unset GNUPGHOME

# The recipes bin/unpublish-plan reads: bar has taken foo-cli over from foo,
# whose own recipe is gone, and arm-tool only for aarch64.
export OMARCHY_PKGBUILDS="$T/pkgbuilds"
mkdir -p "$OMARCHY_PKGBUILDS"/{bar,arm}/.omarchy
printf 'pkgbase=bar\npkgname=(bar foo-cli)\npkgver=1\npkgrel=1\narch=(x86_64 aarch64)\n' > "$OMARCHY_PKGBUILDS/bar/PKGBUILD"
printf 'pkgname=arm-tool\npkgver=1\npkgrel=1\narch=(aarch64)\n' > "$OMARCHY_PKGBUILDS/arm/PKGBUILD"
for r in bar arm; do echo '{"source": "local"}' > "$OMARCHY_PKGBUILDS/$r/.omarchy/package.json"; done

mkpkg() { # mkpkg <base> [second pkgname]
  local d="$T/src/$1"; mkdir -p "$d"; cd "$d"
  {
    if [[ -n ${2:-} ]]; then
      printf 'pkgbase=%s\npkgname=(%s %s)\n' "$1" "$1" "$2"
      printf 'package_%s(){ install -Dm644 /dev/null "$pkgdir/usr/share/%s"; }\n' "$1" "$1"
      printf 'package_%s(){ install -Dm644 /dev/null "$pkgdir/usr/share/%s"; }\n' "$2" "$2"
    else
      printf 'pkgname=%s\npackage(){ install -Dm644 /dev/null "$pkgdir/usr/share/%s"; }\n' "$1" "$1"
    fi
    printf 'pkgver=1.0\npkgrel=1\narch=(x86_64)\n'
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
if (( EUID == 0 )); then
  id -u fixture >/dev/null 2>&1 || useradd -m fixture
  mkdir -p "$T/src"; chmod 755 "$T/src"
fi
mkpkg alpha >/dev/null & p1=$!
mkpkg beta >/dev/null & p2=$!
mkpkg split split-extra >/dev/null & p3=$!
mkpkg gamma gamma-retired >/dev/null & p4=$!
for p in "$p1" "$p2" "$p3" "$p4"; do wait "$p"; done

unpub() { "$ROOT/bin/unpublish-packages" --remote "$REMOTE" --mirror edge --arch x86_64 "$@" >"$T/out" 2>&1; }
entries() { tar -tf "$REMOTE/edge/x86_64/omarchy.db.tar.zst" | grep '/$' | tr -d / | sort | tr '\n' ' '; }
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; cat "$T/out"; exit 1; }

REAL_RCLONE=$(command -v rclone)
FAKEBIN="$T/fakebin"; mkdir -p "$FAKEBIN"
cat <<RCLONE_EOF > "$FAKEBIN/rclone"
#!/bin/bash
if [[ \${1:-} == lsf && -n \${FAIL_LSF_RC:-} ]]; then
  [[ -n \${FAIL_LSF_STDOUT:-} ]] && printf '%s\n' "\$FAIL_LSF_STDOUT"
  echo "simulated rclone lsf failure (rc=\$FAIL_LSF_RC)" >&2
  exit "\$FAIL_LSF_RC"
fi
if [[ (\${1:-} == copy || \${1:-} == copyto) && -n \${FAIL_COPY_RC:-} && " \$* " == *"\${FAIL_COPY_MATCH:-}"* ]]; then
  echo "simulated rclone \${1} failure (rc=\$FAIL_COPY_RC)" >&2
  exit "\$FAIL_COPY_RC"
fi
exec "$REAL_RCLONE" "\$@"
RCLONE_EOF
chmod +x "$FAKEBIN/rclone"

# A split package another recipe has taken over stays when its old pkgbase is
# retired, on a channel the new recipe's build has not reached. Also when it is
# all that is left of that pkgbase.
mkpkg foo foo-cli >/dev/null
mkpkg old arm-tool >/dev/null
stable_entries() { tar -tf "$REMOTE/stable/x86_64/omarchy.db.tar.zst" | grep '/$' | tr -d / | sort | tr '\n' ' '; }
"$ROOT/bin/publish-artifact" --init --remote "$REMOTE" --mirror stable --arch x86_64 \
  "$T/src/foo"/*.pkg.tar.zst "$T/src/old"/*.pkg.tar.zst >"$T/out" 2>&1 || fail "stable bootstrap"
unpub --mirror stable foo && [[ "$(stable_entries)" == "arm-tool-1.0-1 foo-cli-1.0-1 old-1.0-1 " ]] \
  && pass "retiring a pkgbase keeps a split package another recipe builds now" || fail "taken-over split: $(stable_entries)"
unpub --mirror stable foo && grep -q 'nothing to remove' "$T/out" && [[ "$(stable_entries)" == "arm-tool-1.0-1 foo-cli-1.0-1 old-1.0-1 " ]] \
  && pass "re-running with only the taken-over split package left is a no-op" || fail "taken-over re-run: $(stable_entries)"
unpub --mirror stable old && [[ "$(stable_entries)" == "foo-cli-1.0-1 " ]] \
  && pass "a split package taken over only for another architecture is removed" || fail "other-arch split: $(stable_entries)"
printf 'return 1\n' > "$OMARCHY_PKGBUILDS/arm/PKGBUILD"
"$ROOT/bin/publish-artifact" --remote "$REMOTE" --mirror stable --arch x86_64 "$T/src/foo"/foo-1*.pkg.tar.zst >"$T/out" 2>&1 || fail "stable republish"
unpub --mirror stable foo && fail "an unreadable recipe should fail closed"
grep -q 'nothing removed' "$T/out" && [[ "$(stable_entries)" == "foo-1.0-1 foo-cli-1.0-1 " ]] \
  && pass "an unreadable recipe stops the removal" || fail "unreadable recipe: $(stable_entries)"
rm -r "$OMARCHY_PKGBUILDS/arm"

# Missing channel directory (rclone lsf rc=3) fails closed.
if unpub alpha; then
  fail "missing directory should fail closed"
else
  grep -q 'Failed to list' "$T/out" && pass "missing channel directory fails closed" || fail "missing dir reason"
fi

# Existing empty channel directory (rclone lsf rc=0, no db) is a clean no-op.
mkdir -p "$REMOTE/edge/x86_64"
unpub alpha && grep -q 'nothing to remove' "$T/out" \
  && pass "existing empty channel with no db is a no-op" || fail "empty channel no-op"

# Partial database artifact (omarchy.db without omarchy.db.tar.zst) fails closed.
touch "$REMOTE/edge/x86_64/omarchy.db"
if unpub alpha; then
  fail "partial db artifacts should fail closed"
else
  grep -q 'partial database artifacts' "$T/out" \
    && pass "unpublish fails closed when partial database artifacts exist" || fail "unpub partial db"
fi
rm "$REMOTE/edge/x86_64/omarchy.db"

# Bootstrap channel with alpha, beta, and split/split-extra.
"$ROOT/bin/publish-artifact" --init --remote "$REMOTE" --mirror edge --arch x86_64 \
  "$T/src/alpha"/*.pkg.tar.zst "$T/src/beta"/*.pkg.tar.zst "$T/src/split"/*.pkg.tar.zst "$T/src/gamma"/*.pkg.tar.zst >"$T/out" 2>&1 \
  || fail "bootstrap publish"

# Transient rclone lsf error (rc=1 / rc=5) fails closed and leaves db intact.
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
for rc in 1 5; do
  if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=$rc unpub alpha; then
    fail "rclone lsf rc=$rc should fail closed"
  else
    grep -q 'Failed to list' "$T/out" && grep -q 'simulated rclone lsf failure' "$T/out" \
      && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
      && pass "rclone lsf rc=$rc fails closed and preserves db" || fail "lsf rc=$rc"
  fi
done
if PATH="$FAKEBIN:$PATH" FAIL_LSF_RC=1 FAIL_LSF_STDOUT=omarchy.db.tar.zst unpub alpha; then
  fail "failed rclone lsf emitting db name should fail closed"
else
  grep -q 'Failed to list' "$T/out" \
    && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
    && pass "unpublish fails closed when rclone lsf emits db name before failing" || fail "unpub partial stdout"
fi

# Unpublishing a single retired split pkgname removes only that entry and keeps its sibling.
unpub gamma-retired && [[ "$(entries)" == "alpha-1.0-1 beta-1.0-1 gamma-1.0-1 split-1.0-1 split-extra-1.0-1 " ]] \
  && pass "unpublishing a retired split pkgname removes only that entry" || fail "split pkgname unpublish: $(entries)"

# Unpublishing a split pkgbase removes all split outputs and keeps the rest.
unpub split gamma && [[ "$(entries)" == "alpha-1.0-1 beta-1.0-1 " ]] \
  && pass "unpublishing a pkgbase removes its split packages and keeps others" || fail "split unpublish: $(entries)"

# Re-running for an already-absent package is a clean no-op.
unpub split && grep -q 'nothing to remove' "$T/out" && [[ "$(entries)" == "alpha-1.0-1 beta-1.0-1 " ]] \
  && pass "unpublishing an absent package is a no-op" || fail "absent package"

# No .old backup files from repo-remove may be uploaded to the remote, and
# omarchy.files.tar.zst must stay in sync with omarchy.db.tar.zst.
if compgen -G "$REMOTE/edge/x86_64/*.old" >/dev/null; then
  fail "repo-remove .old backup files leaked to remote: $(ls "$REMOTE/edge/x86_64"/*.old)"
else
  files_entries=$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | grep '/$' | tr -d / | sort | tr '\n' ' ')
  [[ "$files_entries" == "alpha-1.0-1 beta-1.0-1 " ]] \
    && pass "unpublish excludes .old backups and preserves omarchy.files entries" || fail "files entries: $files_entries"
fi

# Missing, corrupt, or failed omarchy.files.tar.zst pull must fail closed.
db_sum_before=$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")
files_bak="$T/omarchy.files.tar.zst.bak"
cp "$REMOTE/edge/x86_64/omarchy.files.tar.zst" "$files_bak"

rm "$REMOTE/edge/x86_64/omarchy.files.tar.zst"
unpub alpha && fail "missing omarchy.files.tar.zst should fail closed" || true
cp "$files_bak" "$REMOTE/edge/x86_64/omarchy.files.tar.zst"
grep -q 'Failed to pull omarchy.files.tar.zst' "$T/out" \
  && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "unpublish fails closed when omarchy.files.tar.zst is missing" || fail "unpub missing files db"

printf 'corrupt archive\n' > "$REMOTE/edge/x86_64/omarchy.files.tar.zst"
unpub alpha && fail "corrupt omarchy.files.tar.zst should fail closed" || true
cp "$files_bak" "$REMOTE/edge/x86_64/omarchy.files.tar.zst"
[[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "unpublish fails closed when omarchy.files.tar.zst is corrupt" || fail "unpub corrupt files db"

PATH="$FAKEBIN:$PATH" FAIL_COPY_RC=1 FAIL_COPY_MATCH="/omarchy.files.tar.zst" unpub alpha \
  && fail "rclone copy failure on omarchy.files.tar.zst should fail closed" || true
grep -q 'simulated rclone copy failure' "$T/out" \
  && [[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  && pass "unpublish fails closed on rclone copy failure for omarchy.files.tar.zst" || fail "unpub files copy failure"

# Mid-upload failure after omarchy.files* and omarchy.db land (failing on omarchy.db.tar.zst):
# retry must not skip as a no-op and must leave all 4 metadata objects in sync.
PATH="$FAKEBIN:$PATH" FAIL_COPY_RC=1 FAIL_COPY_MATCH="/omarchy.db.tar.zst --s3-no-head --checksum" unpub alpha \
  && fail "failed omarchy.db.tar.zst upload should fail closed" || true
[[ "$(sha256sum "$REMOTE/edge/x86_64/omarchy.db.tar.zst")" == "$db_sum_before" ]] \
  || fail "omarchy.db.tar.zst changed despite simulated failure"
unpub alpha && [[ "$(entries)" == "beta-1.0-1 " ]] \
  && cmp -s "$REMOTE/edge/x86_64/omarchy.db" "$REMOTE/edge/x86_64/omarchy.db.tar.zst" \
  && cmp -s "$REMOTE/edge/x86_64/omarchy.files" "$REMOTE/edge/x86_64/omarchy.files.tar.zst" \
  && [[ "$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | sort | tr '\n' ' ')" == "beta-1.0-1/ beta-1.0-1/desc beta-1.0-1/files " ]] \
  && ! compgen -G "$REMOTE/edge/x86_64/*.old" >/dev/null \
  && pass "unpublish retries cleanly after partial metadata upload" || fail "unpub retry"

# Removing the last remaining package leaves a valid 0-entry db/files pair, and
# re-running against that empty initialized channel is a clean no-op.
unpub beta && [[ "$(tar -tf "$REMOTE/edge/x86_64/omarchy.db.tar.zst" | grep -c '/$' || true)" == "0" ]] \
  && [[ "$(tar -tf "$REMOTE/edge/x86_64/omarchy.files.tar.zst" | grep -c '/$' || true)" == "0" ]] \
  && unpub beta && grep -q 'nothing to remove' "$T/out" \
  && pass "removing last package leaves valid empty db/files and re-run is a no-op" || fail "last package unpublish"

# --simulate-world runs bin/simulate-world before uploading and refuses on failure.
"$ROOT/bin/publish-artifact" --remote "$REMOTE" --mirror edge --arch x86_64 "$(mkpkg omega)" >/dev/null
SIMUROOT="$T/sim-unpub-root"; mkdir -p "$SIMUROOT/bin"
cp -r "$ROOT/helpers" "$SIMUROOT/"
cp "$ROOT/bin/unpublish-packages" "$SIMUROOT/bin/"
printf '#!/bin/bash\nprintf "%%s\n" "$*" > "%s/sim-unpub-args"\nexit 1\n' "$T" > "$SIMUROOT/bin/simulate-world"
chmod +x "$SIMUROOT/bin/simulate-world"
before_u=$(entries)
! "$SIMUROOT/bin/unpublish-packages" --remote "$REMOTE" --simulate-world --mirror edge --arch x86_64 omega >"$T/out" 2>&1 \
  && grep -q 'Refusing upload: world simulation failed' "$T/out" \
  && grep -q -- '--allow-pending-rebuilds' "$T/sim-unpub-args" \
  && [[ "$(entries)" == "$before_u" ]] \
  && pass "--simulate-world on edge passes --allow-pending-rebuilds and refuses on failure" || fail "unpublish edge --simulate-world refusal"

"$ROOT/bin/publish-artifact" --remote "$REMOTE" --mirror rc --arch x86_64 --init "$(mkpkg omega-rc)" >/dev/null
! "$SIMUROOT/bin/unpublish-packages" --remote "$REMOTE" --simulate-world --mirror rc --arch x86_64 omega-rc >"$T/out" 2>&1 \
  && grep -q 'Refusing upload: world simulation failed' "$T/out" \
  && ! grep -q -- '--allow-pending-rebuilds' "$T/sim-unpub-args" \
  && pass "--simulate-world on rc does not pass --allow-pending-rebuilds" || fail "unpublish rc --simulate-world refusal"
