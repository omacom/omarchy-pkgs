#!/usr/bin/env bash
# Runs package-user-setup against stub systemctl, systemd-detect-virt and systemd-notify, in a folder this test makes.
set -euo pipefail
here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
helper="$here/package-user-setup"
hook="$here/90-pods-user-setup.hook"
recipe="$here/PKGBUILD"
fixture_parent=$(realpath -e -- "${TMPDIR:-/tmp}")
# A colon splits every PATH entry built from the fixture, so the machine's own commands would run in place of the stubs.
if [[ $fixture_parent == *:* ]]; then
    printf 'refusing to run with a colon in the temporary folder: %s\n' "$fixture_parent" >&2
    exit 1
fi
fixture=$(mktemp -d "$fixture_parent/pods-package-user-setup.XXXXXX")
touch "$fixture/.pods-package-user-setup-fixture"
cleanup() {
    local result=$?
    if [[ $fixture == "$fixture_parent"/pods-package-user-setup.* && -f $fixture/.pods-package-user-setup-fixture ]]; then
        if ((result != 0)) && [[ -f $fixture/result.log ]]; then cat -- "$fixture/result.log" >&2; fi
        rm -rf -- "$fixture"
    fi
}
trap cleanup EXIT
[[ $fixture == /?* && -f $fixture/.pods-package-user-setup-fixture ]]
printf 'Package-user-setup fixture: %s\n' "$fixture"
cd -- "$fixture"
mkdir stubs
export PATH="$fixture/stubs:$PATH"
export TEST_COMMANDS="$fixture/commands.log"
export TEST_LIMITS="$fixture/limits.log"
two_managers=$'user@1000.service loaded active running User Manager for UID 1000\nuser@1001.service loaded active running User Manager for UID 1001'

cat > stubs/systemctl <<'STUB'
#!/bin/sh
printf '%s\n' "systemctl $*" >> "$TEST_COMMANDS"
if [ "$1" = list-units ]; then
    printf '%s\n' "${PODS_TEST_MANAGERS:-}"
    exit "${PODS_TEST_LIST_STATUS:-0}"
fi
if [ "$3" = show ]; then
    case "$2" in
        "--machine=${PODS_TEST_SHOW_FAIL_USER:-none}@.host") exit 1 ;;
        "--machine=${PODS_TEST_CUSTOM_USER:-none}@.host") printf '%s\n' '/home/user/.config/systemd/user/podsd.service' ;;
        "--machine=${PODS_TEST_ETC_USER:-none}@.host") printf '%s\n' '/etc/systemd/user/podsd.service' ;;
        *) printf '%s\n' '/usr/lib/systemd/user/podsd.service' ;;
    esac
    exit 0
fi
case "$*" in
    *"--machine=${PODS_TEST_FAIL_USER:-none}@.host"*) exit 1 ;;
esac
STUB
# Logs the two limits it was given, then runs the command with no limit.
cat > stubs/timeout <<'STUB'
#!/bin/sh
printf '%s\n' "$1 $2" >> "$TEST_LIMITS"
shift 2
exec "$@"
STUB
# Exit 0 means the system is a chroot; a call without --chroot is logged, which fails the case.
cat > stubs/systemd-detect-virt <<'STUB'
#!/bin/sh
[ "$*" = --chroot ] || printf '%s\n' "systemd-detect-virt $*" >> "$TEST_COMMANDS"
exit "${PODS_TEST_CHROOT_STATUS:-1}"
STUB
# Exit 0 means the system was booted with systemd; a call without --booted is logged, which fails the case.
cat > stubs/systemd-notify <<'STUB'
#!/bin/sh
[ "$*" = --booted ] || printf '%s\n' "systemd-notify $*" >> "$TEST_COMMANDS"
exit "${PODS_TEST_BOOTED_STATUS:-0}"
STUB
chmod 0755 -- stubs/*

new_case() {
    printf 'Case: %s\n' "$1"
    : > "$TEST_COMMANDS"
    : > "$TEST_LIMITS"
    unset PODS_TEST_CUSTOM_USER PODS_TEST_ETC_USER PODS_TEST_SHOW_FAIL_USER PODS_TEST_MANAGERS PODS_TEST_LIST_STATUS PODS_TEST_FAIL_USER PODS_TEST_CHROOT_STATUS PODS_TEST_BOOTED_STATUS
}

# Runs the helper; its status lands in $status and its stderr in result.log.
run_helper() {
    status=0
    bash "$helper" > "$fixture/result.log" 2>&1 || status=$?
}

fail() {
    printf 'package-user-setup test: %s\n' "$*" >&2
    cat -- "$TEST_COMMANDS" >&2
    exit 1
}

expect_commands() {
    local expected
    expected=$(printf '%s\n' "$@")
    [[ $(cat -- "$TEST_COMMANDS") == "$expected" ]] || fail "unexpected systemctl calls"
}

new_case 'a chroot contacts no user manager'
export PODS_TEST_CHROOT_STATUS=0 PODS_TEST_MANAGERS="$two_managers"
run_helper
((status == 0)) || fail "exit $status in a chroot"
[[ ! -s $TEST_COMMANDS ]] || fail "systemctl ran in a chroot"

new_case 'a system that was not booted contacts no user manager'
export PODS_TEST_BOOTED_STATUS=1 PODS_TEST_MANAGERS="$two_managers"
run_helper
((status == 0)) || fail "exit $status on a system that was not booted"
[[ ! -s $TEST_COMMANDS ]] || fail "systemctl ran on a system that was not booted"

new_case 'no running user manager'
run_helper
((status == 0)) || fail "exit $status with no user manager"
expect_commands 'systemctl list-units user@*.service --state=running --no-legend --plain'

new_case 'two user managers both get the restart and the setup'
export PODS_TEST_MANAGERS=$'user@invalid.service loaded active running Ignored\n'"$two_managers"
run_helper
((status == 0)) || fail "exit $status with two user managers"
expect_commands 'systemctl list-units user@*.service --state=running --no-legend --plain' \
    'systemctl --user --machine=1000@.host show --property=FragmentPath --value podsd.service' \
    'systemctl --user --machine=1000@.host try-restart podsd.service' \
    'systemctl --user --machine=1000@.host start --no-block pods-setup.service' \
    'systemctl --user --machine=1001@.host show --property=FragmentPath --value podsd.service' \
    'systemctl --user --machine=1001@.host try-restart podsd.service' \
    'systemctl --user --machine=1001@.host start --no-block pods-setup.service'
# Three calls for each of the two managers, and every one carries the same two limits.
user_manager_calls=6
[[ $(wc -l < "$TEST_LIMITS") -eq $user_manager_calls ]] || fail 'a user manager call ran without a time limit'
[[ $(sort -u -- "$TEST_LIMITS") == '--kill-after=5s 30s' ]] || fail 'a user manager call ran with other limits'

new_case 'a home unit and an /etc unit are left running and setup is still started'
export PODS_TEST_MANAGERS="$two_managers" PODS_TEST_CUSTOM_USER=1000 PODS_TEST_ETC_USER=1001
run_helper
((status == 0)) || fail "exit $status with a home unit and an /etc unit"
expect_commands 'systemctl list-units user@*.service --state=running --no-legend --plain' \
    'systemctl --user --machine=1000@.host show --property=FragmentPath --value podsd.service' \
    'systemctl --user --machine=1000@.host start --no-block pods-setup.service' \
    'systemctl --user --machine=1001@.host show --property=FragmentPath --value podsd.service' \
    'systemctl --user --machine=1001@.host start --no-block pods-setup.service'

new_case 'a unit that cannot be located is not restarted and setup is still started'
export PODS_TEST_MANAGERS=${two_managers%%$'\n'*} PODS_TEST_SHOW_FAIL_USER=1000
run_helper
((status == 0)) || fail "exit $status when the unit cannot be located"
grep -Fxq ':: Could not locate podsd.service for user 1000; restart podsd.service in that session.' result.log || fail 'no notice for the unit that cannot be located'
expect_commands 'systemctl list-units user@*.service --state=running --no-legend --plain' \
    'systemctl --user --machine=1000@.host show --property=FragmentPath --value podsd.service' \
    'systemctl --user --machine=1000@.host start --no-block pods-setup.service'

new_case 'the first user fails and the second is still served'
export PODS_TEST_MANAGERS="$two_managers" PODS_TEST_FAIL_USER=1000
run_helper
((status == 0)) || fail "exit $status when one user fails"
grep -Fq 'Could not restart Pods for user 1000' result.log || fail 'no restart notice for user 1000'
grep -Fq 'Could not start Pods setup for user 1000' result.log || fail 'no setup notice for user 1000'
grep -Fxq 'systemctl --user --machine=1001@.host start --no-block pods-setup.service' "$TEST_COMMANDS" ||
    fail 'user 1001 was not served after user 1000 failed'

new_case 'the last user fails and the helper still exits 0'
export PODS_TEST_MANAGERS="$two_managers" PODS_TEST_FAIL_USER=1001
run_helper
((status == 0)) || fail "exit $status when the last user fails"
grep -Fq 'Could not start Pods setup for user 1001' result.log || fail 'no setup notice for user 1001'

new_case 'the manager list fails and the helper serves nobody'
export PODS_TEST_MANAGERS="$two_managers" PODS_TEST_LIST_STATUS=1
run_helper
((status == 0)) || fail "exit $status when the manager list fails"
grep -Fq 'Could not list the user managers' result.log || fail 'no notice for the failed manager list'
expect_commands 'systemctl list-units user@*.service --state=running --no-legend --plain'

new_case 'the hook and the recipe agree on the helper'
grep -Fxq 'Operation = Install' "$hook" || fail 'the hook does not run on install'
grep -Fxq 'Operation = Upgrade' "$hook" || fail 'the hook does not run on upgrade'
grep -Fxq 'Type = Package' "$hook" || fail 'the hook does not trigger on packages'
grep -Fxq 'When = PostTransaction' "$hook" || fail 'the hook does not run after the transaction'
grep -Fxq 'Target = pods' "$hook" || fail 'the hook does not target pods'
grep -Fxq 'Exec = /usr/lib/pods/package-user-setup' "$hook" || fail 'the hook runs another program'
# shellcheck disable=SC2016 # the recipe's own text, matched literally
grep -Fq '"$pkgdir/usr/lib/pods/package-user-setup"' "$recipe" || fail 'the recipe installs the helper elsewhere'
# shellcheck disable=SC2016 # the recipe's own text, matched literally
grep -Fq '"$pkgdir/usr/share/libalpm/hooks/90-pods-user-setup.hook"' "$recipe" || fail 'the recipe installs the hook elsewhere'
printf '%s\n' 'Package-user-setup tests passed'
