#!/bin/bash
set -euo pipefail

package_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
script="$package_dir/package-remove"
hook="$package_dir/remove-user-service.hook"
pkgbuild="$package_dir/PKGBUILD"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

make_stubs() {
  local dir=$1
  mkdir -p "$dir"
  cat >"$dir/systemd-detect-virt" <<'EOF'
#!/bin/bash
exit "${STUB_CHROOT_RC:-1}"
EOF
  cat >"$dir/systemd-notify" <<'EOF'
#!/bin/bash
exit "${STUB_BOOTED_RC:-0}"
EOF
  cat >"$dir/systemctl" <<'EOF'
#!/bin/bash
set -eu
printf '%s\n' "$*" >>"$STUB_LOG"
if [[ ${1-} == list-units ]]; then
  printf '%s' "${STUB_MANAGERS-}"
  exit 0
fi
if [[ ${1-} == --user && ${2-} == --machine=* ]]; then
  machine=${2#--machine=}
  uid=${machine%%@*}
  shift 2
  case ${1-} in
    show)
      case ${3-} in
        --property=LoadState)
          var="STUB_LOAD_${uid}"
          printf '%s\n' "${!var:-loaded}"
          ;;
        --property=ExecStart)
          var="STUB_EXEC_${uid}"
          default='{ path=/usr/bin/omacloud ; argv[]=/usr/bin/omacloud watch ; }'
          printf '%s\n' "${!var-$default}"
          ;;
        --property=ActiveState)
          var="STUB_ACTIVE_${uid}"
          printf '%s\n' "${!var:-inactive}"
          ;;
        *) exit 2 ;;
      esac
      ;;
    stop)
      var="STUB_STOP_RC_${uid}"
      exit "${!var:-0}"
      ;;
    reset-failed)
      exit 0
      ;;
    *) exit 2 ;;
  esac
  exit 0
fi
exit 2
EOF
  chmod +x "$dir/systemd-detect-virt" "$dir/systemd-notify" "$dir/systemctl"
}

stubs="$tmp/bin"
make_stubs "$stubs"

# 1. Skips cleanly in chroot or unbooted offline image builds.
log="$tmp/chroot.log"
: >"$log"
PATH="$stubs:$PATH" STUB_LOG="$log" STUB_CHROOT_RC=0 STUB_BOOTED_RC=0 "$script"
[[ ! -s $log ]]

log="$tmp/offline.log"
: >"$log"
PATH="$stubs:$PATH" STUB_LOG="$log" STUB_CHROOT_RC=1 STUB_BOOTED_RC=1 "$script"
[[ ! -s $log ]]

# 2. Stops active unit, resets failed unit, skips not-found/masked, preserves custom ExecStart.
log="$tmp/mixed.log"
: >"$log"
PATH="$stubs:$PATH" \
  STUB_LOG="$log" \
  STUB_MANAGERS=$'user@1000.service loaded active running User Manager\nuser@1001.service loaded active running User Manager\nuser@1002.service loaded active running User Manager\nuser@1003.service loaded active running User Manager\nuser@1004.service loaded active running User Manager\n' \
  STUB_LOAD_1000=loaded \
  STUB_ACTIVE_1000=inactive \
  STUB_LOAD_1001=loaded \
  STUB_ACTIVE_1001=failed \
  STUB_LOAD_1002=not-found \
  STUB_LOAD_1003=masked \
  STUB_LOAD_1004=loaded \
  STUB_EXEC_1004='{ path=/home/alice/bin/omacloud ; argv[]=/home/alice/bin/omacloud watch ; }' \
  "$script"

assert_absent() {
  if grep -q -- "$1" "$2"; then
    echo "unexpected match '$1' in $2" >&2
    exit 1
  fi
}

grep -qx -- '--user --machine=1000@.host stop omacloud.service' "$log"
assert_absent '--machine=1000@.host reset-failed' "$log"
grep -qx -- '--user --machine=1001@.host stop omacloud.service' "$log"
grep -qx -- '--user --machine=1001@.host reset-failed omacloud.service' "$log"
assert_absent '--machine=1002@.host stop' "$log"
assert_absent '--machine=1003@.host stop' "$log"
assert_absent '--machine=1004@.host stop' "$log"

# 3. Fails non-zero when stopping a user's service fails.
log="$tmp/fail.log"
: >"$log"
if PATH="$stubs:$PATH" \
    STUB_LOG="$log" \
    STUB_MANAGERS=$'user@1000.service loaded active running User Manager\n' \
    STUB_STOP_RC_1000=1 \
    "$script" 2>/dev/null; then
  echo "expected package-remove to fail when stop fails" >&2
  exit 1
fi

# 4. Hook metadata and ConditionPathExists patch.
grep -qx 'Operation = Remove' "$hook"
grep -qx 'Target = omacloud' "$hook"
grep -qx 'When = PreTransaction' "$hook"
grep -qx 'Exec = /usr/lib/omacloud/package-remove' "$hook"
grep -qx 'AbortOnFail' "$hook"

printf '[Unit]\nConditionPathExists=%%h/.config/omacloud/config.toml\n' >"$tmp/in.service"
sed 's|^ConditionPathExists=%h/\.config/omacloud/config\.toml$|ConditionPathExists=%E/omacloud/config.toml|' \
  "$tmp/in.service" >"$tmp/out.service"
grep -qx 'ConditionPathExists=%E/omacloud/config.toml' "$tmp/out.service"
grep -q 'ConditionPathExists=%E/omacloud/config.toml' "$pkgbuild"

echo "omacloud packaging tests passed"
