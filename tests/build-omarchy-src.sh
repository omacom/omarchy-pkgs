#!/bin/bash
# Verify bin/build --omarchy-src and helpers/fetch-omarchy-src end to end
# inside an isolated scratch workspace (works when $ROOT is mounted read-only).
set -euo pipefail

ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT

fail() { echo "FAIL: $*" >&2; exit 1; }
pass() { echo "PASS: $*"; }

ARCH=$(uname -m)

WS="$T/ws"
mkdir -p "$WS/bin" "$WS/build" "$WS/pkgbuilds/omarchy-boot-systemd" "$T/fakebin" "$T/src"
cp "$ROOT/bin/build" "$WS/bin/build"
cp -R "$ROOT/helpers" "$WS/helpers"
cp "$ROOT/pkgbuilds/omarchy-boot-systemd/PKGBUILD" "$WS/pkgbuilds/omarchy-boot-systemd/PKGBUILD"

cat > "$T/fakebin/docker" <<'DOCKER'
#!/bin/bash
set -euo pipefail
cmd=${1:-}; shift || true
printf 'docker %s\n' "$cmd" >> "$FAKE_LOG"
case "$cmd" in
  info|image) exit 0 ;;
  run)
    plan_dir="" is_dry=0 has_ro=0 has_env=0
    for arg in "$@"; do
      case "$arg" in
        DRY_RUN=true) is_dry=1 ;;
        *:/omarchy-src:ro) has_ro=1 ;;
        OMARCHY_SRC=/omarchy-src) has_env=1 ;;
        *:/build-plan) plan_dir=${arg%%:*} ;;
      esac
    done
    if (( is_dry )); then
      printf 'plan ro=%d env=%d\n' "$has_ro" "$has_env" >> "$FAKE_LOG"
      printf 'omarchy-boot-systemd\n' > "$plan_dir/packages"
      : > "$plan_dir/skipped"
      : > "$plan_dir/dependencies"
    else
      printf 'build ro=%d env=%d\n' "$has_ro" "$has_env" >> "$FAKE_LOG"
    fi
    exit 0
    ;;
esac
DOCKER
chmod +x "$T/fakebin/docker"

# 1. Ambient OMARCHY_SRC does not break --help or leak into builds.
OMARCHY_SRC="$T/nonexistent" "$WS/bin/build" --help >/dev/null \
  || fail "ambient OMARCHY_SRC broke --help"
: > "$T/fake.log"
PATH="$T/fakebin:$PATH" CONTAINER_ENGINE=docker OMARCHY_SKIP_BUILDER_IMAGE=1 \
  OMARCHY_SRC="$T/src" FAKE_LOG="$T/fake.log" \
  "$WS/bin/build" --mirror rc --arch "$ARCH" --package omarchy-boot-systemd >/dev/null 2>&1 \
  || fail "bin/build with ambient OMARCHY_SRC failed"
[[ $(grep -E '^(plan|build) ' "$T/fake.log" | tr '\n' ';') == "plan ro=0 env=0;build ro=0 env=0;" ]] \
  || fail "ambient OMARCHY_SRC leaked into build: $(cat "$T/fake.log")"
pass "bin/build ignores ambient OMARCHY_SRC"

# 2. Trailing, empty, or nonexistent --omarchy-src fails closed before any Docker call.
: > "$T/fake.log"
if PATH="$T/fakebin:$PATH" CONTAINER_ENGINE=docker OMARCHY_SKIP_BUILDER_IMAGE=1 \
  FAKE_LOG="$T/fake.log" \
  "$WS/bin/build" --mirror rc --arch "$ARCH" --package omarchy-boot-systemd --omarchy-src >"$T/err" 2>&1; then
  fail "trailing --omarchy-src without operand was accepted"
fi
grep -q -- '--omarchy-src requires a non-empty directory' "$T/err" || fail "unexpected error: $(cat "$T/err")"
[[ ! -s "$T/fake.log" ]] || fail "docker ran on trailing --omarchy-src: $(cat "$T/fake.log")"
pass "bin/build refuses trailing --omarchy-src without operand before Docker runs"

: > "$T/fake.log"
if PATH="$T/fakebin:$PATH" CONTAINER_ENGINE=docker OMARCHY_SKIP_BUILDER_IMAGE=1 \
  FAKE_LOG="$T/fake.log" \
  "$WS/bin/build" --mirror rc --arch "$ARCH" --omarchy-src "" --package omarchy-boot-systemd >"$T/err" 2>&1; then
  fail "empty --omarchy-src was accepted"
fi
grep -q -- '--omarchy-src requires a non-empty directory' "$T/err" || fail "unexpected error: $(cat "$T/err")"
[[ ! -s "$T/fake.log" ]] || fail "docker ran on empty --omarchy-src: $(cat "$T/fake.log")"
pass "bin/build refuses empty --omarchy-src before Docker runs"

: > "$T/fake.log"
if PATH="$T/fakebin:$PATH" CONTAINER_ENGINE=docker OMARCHY_SKIP_BUILDER_IMAGE=1 \
  FAKE_LOG="$T/fake.log" \
  "$WS/bin/build" --mirror rc --arch "$ARCH" --omarchy-src "$T/missing" --package omarchy-boot-systemd >"$T/err" 2>&1; then
  fail "missing --omarchy-src was accepted"
fi
grep -q -- '--omarchy-src directory not found' "$T/err" || fail "unexpected error: $(cat "$T/err")"
[[ ! -s "$T/fake.log" ]] || fail "docker ran on missing --omarchy-src: $(cat "$T/fake.log")"
pass "bin/build refuses missing --omarchy-src before Docker runs"

# 3. Explicit --omarchy-src mounts :ro only on build containers (not planning).
: > "$T/fake.log"
PATH="$T/fakebin:$PATH" CONTAINER_ENGINE=docker OMARCHY_SKIP_BUILDER_IMAGE=1 \
  FAKE_LOG="$T/fake.log" \
  "$WS/bin/build" --mirror rc --arch "$ARCH" --omarchy-src "$T/src" --package omarchy-boot-systemd >/dev/null 2>&1 \
  || fail "bin/build with --omarchy-src failed"
[[ $(grep -E '^(plan|build) ' "$T/fake.log" | tr '\n' ';') == "plan ro=0 env=0;build ro=1 env=1;" ]] \
  || fail "unexpected docker calls: $(cat "$T/fake.log")"
pass "bin/build --omarchy-src mounts read-only on build containers only"

# 4. Exercise real helpers/fetch-omarchy-src against a local upstream repo:
#    pin c2 (child of c1) so we also verify --depth=1 omits the parent object.
git init -q "$T/upstream"
printf 'hello\n' > "$T/upstream/README"
git -C "$T/upstream" add README
git -C "$T/upstream" -c user.name=t -c user.email=t@t commit -q -m init
c1=$(git -C "$T/upstream" rev-parse HEAD)
printf 'second\n' > "$T/upstream/README"
git -C "$T/upstream" add README
git -C "$T/upstream" -c user.name=t -c user.email=t@t commit -q -m second
c2=$(git -C "$T/upstream" rev-parse HEAD)
mkdir -p "$T/upstream/.git/info"
printf '* -export-subst -export-ignore\n' > "$T/upstream/.git/info/attributes"
sum2=$(git -c core.abbrev=no -C "$T/upstream" archive --format tar "$c2" | sha256sum | cut -d' ' -f1)

mkdir -p "$T/fetch-ws/pkgbuilds/pkg-a" "$T/fetch-ws/pkgbuilds/pkg-b"
cat > "$T/fetch-ws/pkgbuilds/pkg-a/PKGBUILD" <<PB
_commit='$c2'
sha256sums=('$sum2')
PB
cat > "$T/fetch-ws/pkgbuilds/pkg-b/PKGBUILD" <<PB
_commit='$c2'
sha256sums=('$sum2')
PB

# 4a. Matching pins + checksum succeed and fetch shallowly (no parent commit c1).
(cd "$T/fetch-ws" && OMARCHY_UPSTREAM_URL="file://$T/upstream" "$ROOT/helpers/fetch-omarchy-src" "$T/out-ok" pkg-a pkg-b) \
  || fail "matching pins failed"
[[ $(git -C "$T/out-ok" rev-parse HEAD) == "$c2" && $(cat "$T/out-ok/README") == "second" ]] \
  || fail "wrong checkout contents"
[[ $(git -C "$T/out-ok" rev-parse --is-shallow-repository) == "true" ]] \
  || fail "fetched repo is not shallow"
! git -C "$T/out-ok" cat-file -e "$c1^{commit}" 2>/dev/null \
  || fail "shallow fetch unexpectedly downloaded parent commit $c1"
pass "fetch-omarchy-src shallow-fetches verified pinned commit without parent history"

# 4b. Wrong sha256sum fails closed.
bad_sum=$(printf '0%.0s' {1..64})
cat > "$T/fetch-ws/pkgbuilds/pkg-a/PKGBUILD" <<PB
_commit='$c2'
sha256sums=('$bad_sum')
PB
cat > "$T/fetch-ws/pkgbuilds/pkg-b/PKGBUILD" <<PB
_commit='$c2'
sha256sums=('$bad_sum')
PB
if (cd "$T/fetch-ws" && OMARCHY_UPSTREAM_URL="file://$T/upstream" "$ROOT/helpers/fetch-omarchy-src" "$T/out-badsum" pkg-a pkg-b) >"$T/err" 2>&1; then
  fail "wrong sha256sum was accepted"
fi
grep -q -- 'omarchy source sha256 mismatch' "$T/err" || fail "unexpected error: $(cat "$T/err")"
pass "fetch-omarchy-src refuses wrong archive sha256sum"

# 4c. The pinned git archive checksum remains first when a local source follows.
cat > "$T/fetch-ws/pkgbuilds/pkg-a/PKGBUILD" <<PB
_commit='$c2'
source=("omarchy::git+https://example.test/omarchy.git#commit=\$_commit" "10-omarchy-build-load.conf")
sha256sums=('$sum2' '$bad_sum')
PB
cat > "$T/fetch-ws/pkgbuilds/pkg-b/PKGBUILD" <<PB
_commit='$c2'
source=("omarchy::git+https://example.test/omarchy.git#commit=\$_commit" "10-omarchy-build-load.conf")
sha256sums=('$sum2' '$(printf '1%.0s' {1..64})')
PB
(cd "$T/fetch-ws" && OMARCHY_UPSTREAM_URL="file://$T/upstream" "$ROOT/helpers/fetch-omarchy-src" "$T/out-multichecksum" pkg-a pkg-b) \
  || fail "additional local source checksums hid the pinned git archive checksum"
[[ $(git -C "$T/out-multichecksum" rev-parse HEAD) == "$c2" ]] || fail "wrong checkout with additional source checksums"
pass "fetch-omarchy-src verifies the pinned git checksum with extra local sources"

# 4d. Empty sha256sums fails closed.
cat > "$T/fetch-ws/pkgbuilds/pkg-a/PKGBUILD" <<PB
_commit='$c2'
sha256sums=()
PB
if (cd "$T/fetch-ws" && OMARCHY_UPSTREAM_URL="file://$T/upstream" "$ROOT/helpers/fetch-omarchy-src" "$T/out-empty-checksum" pkg-a) >"$T/err" 2>&1; then
  fail "an empty sha256sums array was accepted"
fi
grep -q -- 'expected at least 1 checksum, got 0' "$T/err" || fail "unexpected error: $(cat "$T/err")"
pass "fetch-omarchy-src rejects an empty sha256sums array"

# 4e. Mismatched _commit across lockstep packages fails closed.
cat > "$T/fetch-ws/pkgbuilds/pkg-a/PKGBUILD" <<PB
_commit='$c2'
sha256sums=('$sum2')
PB
cat > "$T/fetch-ws/pkgbuilds/pkg-b/PKGBUILD" <<PB
_commit='$c1'
sha256sums=('$sum2')
PB
if (cd "$T/fetch-ws" && OMARCHY_UPSTREAM_URL="file://$T/upstream" "$ROOT/helpers/fetch-omarchy-src" "$T/out-mismatch" pkg-a pkg-b) >"$T/err" 2>&1; then
  fail "mismatched _commit was accepted"
fi
grep -q -- 'lockstep mismatch' "$T/err" || fail "unexpected error: $(cat "$T/err")"
pass "fetch-omarchy-src refuses mismatched lockstep pins"

# 4f. Under umask 0002 with a 0775 destination, strip group/world write bits.
cat > "$T/fetch-ws/pkgbuilds/pkg-a/PKGBUILD" <<PB
_commit='$c2'
sha256sums=('$sum2')
PB
(umask 0002 && mkdir -p "$T/out-umask002" && chmod 775 "$T/out-umask002" &&
  cd "$T/fetch-ws" && OMARCHY_UPSTREAM_URL="file://$T/upstream" "$ROOT/helpers/fetch-omarchy-src" "$T/out-umask002" pkg-a) \
  || fail "fetch-omarchy-src failed under umask 0002"
bad_modes=$(find "$T/out-umask002" ! -type l -perm /022 -printf '%m %p\n')
[[ -z "$bad_modes" ]] || fail "fetch-omarchy-src left writable paths under umask 0002: $bad_modes"
pass "fetch-omarchy-src strips group/world write bits under umask 0002"

grep -q -- 'helpers/fetch-omarchy-src "$src_dir" "${pkg_list\[@\]}"' "$ROOT/.github/workflows/release-rc.yml" \
  || fail "release-rc.yml does not invoke helpers/fetch-omarchy-src"
grep -q -- '--omarchy-src "$src_dir"' "$ROOT/.github/workflows/release-rc.yml" \
  || fail "release-rc.yml does not pass --omarchy-src to bin/build"
pass "release-rc.yml wires helpers/fetch-omarchy-src into bin/build"
