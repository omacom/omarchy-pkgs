#!/bin/bash
# Fast offline CLI and orchestration self-test for bin/check-promotion using a
# fake container engine shim.
set -euo pipefail
ROOT=$(realpath "${BASH_SOURCE[0]%/*}/..")
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
pass() { echo "PASS: $1"; }
fail() { echo "FAIL: $1"; [[ -f $T/out ]] && cat "$T/out"; exit 1; }

FAKEBIN="$T/bin"
mkdir -p "$FAKEBIN" "$T/res"
cat <<'DOCKER_EOF' > "$FAKEBIN/docker"
#!/bin/bash
set -euo pipefail
cmd=${1:-}; shift || true
log() { printf "%s\n" "$*" >> "$FAKE_DOCKER_LOG"; }
case "$cmd" in
  info) log "info" ;;
  image) log "image"; [[ ${1:-} == inspect ]] ;;
  create) log "create"; echo "cid-1" ;;
  start|commit|rm) log "$cmd" ;;
  rmi) log "rmi:$*" ;;
  run)
    platform="" tag="" target="" url="" mode="" args=("$@")
    for ((i = 0; i < ${#args[@]}; i++)); do
      case "${args[$i]}" in
        --platform=*) platform=${args[$i]} ;;
        omarchy-promotion-check:*) tag=${args[$i]} ;;
        *"check-plan"*) mode=check-plan ;;
        *"pacman-key --verify"*"fast-ring-check.sh check "*) mode=check-verified ;;
        _) target=${args[$((i + 1))]:-}; url=${args[$((i + 2))]:-}; break ;;
      esac
    done
    channel=${tag##*-}; file=${target#*=}
    log "run:$mode:$platform:$channel:$target${url:+:$url}"
    [[ ${FAKE_INSPECT_FAIL:-} == "$file:$channel" ]] && exit 1
    [[ -f "$FAKE_RESULTS_DIR/$file.$channel.log" ]] && cat "$FAKE_RESULTS_DIR/$file.$channel.log" >&2
    [[ -f "$FAKE_RESULTS_DIR/$file.$channel" ]] && cat "$FAKE_RESULTS_DIR/$file.$channel"
    exit 0
    ;;
  *) log "unexpected:$cmd $*"; echo "unexpected docker cmd: $cmd $*" >&2; exit 1 ;;
esac
DOCKER_EOF
chmod +x "$FAKEBIN/docker"

expect_rc() {
  local want=$1 desc=$2 rc=0; shift 2
  local -a env_args=()
  while [[ ${1:-} == *=* ]]; do env_args+=("$1"); shift; done
  : > "$T/docker.log"
  env -u CONTAINER_ENGINE "${env_args[@]}" PATH="$FAKEBIN:$PATH" FAKE_DOCKER_LOG="$T/docker.log" \
    FAKE_RESULTS_DIR="$T/res" "$ROOT/bin/check-promotion" "$@" >"$T/out" 2>&1 || rc=$?
  (( rc == want )) || fail "$desc (want=$want got=$rc)"
  if (( want == 2 )) && [[ -s $T/docker.log ]]; then fail "$desc touched docker: $(cat "$T/docker.log")"; fi
  pass "$desc"
}

# --- CLI and plan validation (exit 2, zero docker calls) ---
printf "alpha\talpha\talpha-1.0-1-x86_64.pkg.tar.zst\n" > "$T/valid.plan"
: > "$T/empty.plan"
expect_rc 0 "--help exits 0 without printing code" --help
! grep -q "set -euo" "$T/out" && [[ ! -s $T/docker.log ]] || fail "--help output: $(cat "$T/out")"
expect_rc 2 "unknown option exits 2" --bogus --arch x86_64 --from edge --to rc "$T/valid.plan"
expect_rc 2 "missing --arch value exits 2" --arch
expect_rc 2 "multi-word --arch exits 2" --arch "x86_64 aarch64" --from edge --to rc "$T/valid.plan"
expect_rc 2 "backwards promotion rc -> edge exits 2" --arch x86_64 --from rc --to edge "$T/valid.plan"
expect_rc 2 "empty plan exits 2" --arch x86_64 --from edge --to rc "$T/empty.plan"
expect_rc 2 "extra positional arg exits 2" --arch x86_64 --from edge --to rc "$T/valid.plan" extra
expect_rc 2 "invalid CHECK_PROMOTION_JOBS exits 2" CHECK_PROMOTION_JOBS=0 --arch x86_64 --from edge --to rc "$T/valid.plan"

bad_plans=(
  "duplicate pkgname|alpha\talpha\talpha-1.0-1-x86_64.pkg.tar.zst\nalpha\talpha\talpha-1.0-2-x86_64.pkg.tar.zst\n"
  "empty tab field|alpha\t\talpha-1.0-1-x86_64.pkg.tar.zst\n"
  "extra tab column|alpha\talpha\talpha-1.0-1-x86_64.pkg.tar.zst\textra\n"
  "path traversal pkgname|alpha\t../escape\talpha-1.0-1-x86_64.pkg.tar.zst\n"
  "wrong arch|alpha\talpha\talpha-1.0-1-aarch64.pkg.tar.zst\n"
  "sig file|alpha\talpha\talpha-1.0-1-x86_64.pkg.tar.zst.sig\n"
  "mismatched filename|alpha\talpha\tother-1.0-1-x86_64.pkg.tar.zst\n"
  "NUL byte|alpha\tal\0pha\talpha-1.0-1-x86_64.pkg.tar.zst\n"
)
for spec in "${bad_plans[@]}"; do
  printf "%b" "${spec#*|}" > "$T/bad.plan"
  expect_rc 2 "malformed plan (${spec%%|*}) exits 2" --arch x86_64 --from edge --to rc "$T/bad.plan"
done

# --- aarch64 split plan without trailing newline and prepare-rc.log safe temp dir ---
printf "split\tsplit-bin\tsplit-bin-1.0-1-aarch64.pkg.tar.zst\nsplit\tsplit-data\tsplit-data-1.0-1-any.pkg.tar.zst" > "$T/arm.plan"
expect_rc 0 "aarch64 split plan without trailing newline succeeds" --arch aarch64 --from edge --to rc "$T/arm.plan"
grep -q "run:check-plan:--platform=linux/arm64:rc:split-bin=split-bin-1.0-1-aarch64.pkg.tar.zst" "$T/docker.log" \
  && grep -q "run:check-plan:--platform=linux/arm64:rc:split-data=split-data-1.0-1-any.pkg.tar.zst" "$T/docker.log" \
  && grep -qE "^rmi:omarchy-promotion-check:aarch64-[0-9]+-[^ ]+-edge omarchy-promotion-check:aarch64-[0-9]+-[^ ]+-rc$" "$T/docker.log" \
  && pass "no-newline aarch64 plan checks both targets and cleans up both tags" || fail "arm log: $(cat "$T/docker.log")"

printf "prepare-rc.log\tprepare-rc.log\tprepare-rc.log-1.0-1-x86_64.pkg.tar.zst\n" > "$T/prep.plan"
expect_rc 0 "package named prepare-rc.log does not collide with prepare log" --arch x86_64 --from edge --to rc "$T/prep.plan"

# --- edge -> rc baseline, rule, and inspect crash checks ---
alpha_file="alpha-1.0-1-x86_64.pkg.tar.zst"
printf "link\t/usr/bin/alpha\tlibfoo.so.2 => not found\n" > "$T/res/$alpha_file.rc"
: > "$T/res/$alpha_file.edge"
expect_rc 1 "edge -> rc fails on destination-only link error" --arch x86_64 --from edge --to rc "$T/valid.plan"
cp "$T/res/$alpha_file.rc" "$T/res/$alpha_file.edge"
expect_rc 0 "edge -> rc excuses link error shared with edge" --arch x86_64 --from edge --to rc "$T/valid.plan"
printf "rule\t-\tcannot install\n" >> "$T/res/$alpha_file.rc"
cp "$T/res/$alpha_file.rc" "$T/res/$alpha_file.edge"
expect_rc 1 "rule failure still fails even when edge shares it" --arch x86_64 --from edge --to rc "$T/valid.plan"
rm -f "$T/res"/*
expect_rc 1 "inspect crash exits 1" FAKE_INSPECT_FAIL="$alpha_file:rc" --arch x86_64 --from edge --to rc "$T/valid.plan"
grep -q "the check itself failed" "$T/out" || fail "inspect crash reason"

# --- rc -> stable: link must exist on BOTH rc and edge; verified + URL-encoded edge fetch ---
ufile="alpha-2:1.0+git~rc1@1-1-x86_64.pkg.tar.zst"
printf "alpha\talpha\t%s\n" "$ufile" > "$T/rc.plan"
printf "link\t/usr/bin/alpha\tlibbar.so.1 => not found\n" > "$T/res/$ufile.stable"
cp "$T/res/$ufile.stable" "$T/res/$ufile.rc"
: > "$T/res/$ufile.edge"
expect_rc 1 "rc -> stable refuses link error absent from edge" --arch x86_64 --from rc --to stable "$T/rc.plan"
grep -Fq "run:check-verified:--platform=linux/amd64:edge:$ufile:https://pkgs.omarchy.org/rc/x86_64/alpha-2%3A1.0%2Bgit~rc1%401-1-x86_64.pkg.tar.zst" "$T/docker.log" \
  && grep -qE "^rmi:omarchy-promotion-check:x86_64-[0-9]+-[^ ]+-rc omarchy-promotion-check:x86_64-[0-9]+-[^ ]+-stable omarchy-promotion-check:x86_64-[0-9]+-[^ ]+-edge$" "$T/docker.log" \
  && pass "rc -> stable verifies signature, URL-encodes epoch/special chars, and cleans up all 3 tags" || fail "rc log: $(cat "$T/docker.log")"
cp "$T/res/$ufile.stable" "$T/res/$ufile.edge"
expect_rc 0 "rc -> stable excuses link error shared by both rc and edge" --arch x86_64 --from rc --to stable "$T/rc.plan"
printf '#!/bin/sh\necho "jq unavailable" >&2\nexit 1\n' > "$FAKEBIN/jq"; chmod +x "$FAKEBIN/jq"
expect_rc 1 "rc -> stable fails closed when jq encoding fails" --arch x86_64 --from rc --to stable "$T/rc.plan"
! grep -q "run:check-verified" "$T/docker.log" && grep -q "jq unavailable" "$T/out" || fail "jq failure handling"
rm -f "$FAKEBIN/jq"
