#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export work
mkdir "$work/bin" "$work/db"

# Use an isolated PATH so the tests never queue a service or touch pacman.
for cmd in mktemp rm sha256sum ln; do
  ln -s "$(command -v "$cmd")" "$work/bin/"
done
cat > "$work/bin/stub" <<'EOF'
#!/bin/bash
set -eu
case ${0##*/} in
  systemd-detect-virt) [[ -e $work/chroot ]] ;;
  setpriv) [[ -e $work/user-rex ]] ;;
  journalctl)
    [[ " $* " == *" _SYSTEMD_UNIT=little-arms-install-rex.service "* && " $* " == *" --lines=1 "* ]]
    [[ -e $work/last-message ]] && echo "$(<"$work/last-message")" ;;
  systemd-run)
    [[ " $* " == *" --no-block "* && ${!#} == "/usr/lib/little-arms/install-rex" ]]
    echo queued >> "$work/log"
    [[ ! -e $work/queue-failed ]] ;;
  pacman-conf) echo "$work/db/" ;;
  pacman) [[ $1 == "-Qq" && -e $work/db/$2 ]] ;;
  sleep)
    rm "$work/db/db.lck"
    echo unlocked >> "$work/log" ;;
  curl)
    [[ ${!#} == "https://pkgs.superlogical.com/rex/install.sh" ]]
    [[ " $* " == *" --proto =https "* ]]
    echo fetched >> "$work/log"
    while [[ $1 != "-o" ]]; do shift; done
    printf '%s' "$(<"$work/installer")" > "$2"
    [[ ! -e $work/partial ]] ;;
  pacman-key) echo imported >> "$work/log" ;;
esac
EOF
chmod +x "$work/bin/stub"
for cmd in systemd-detect-virt setpriv journalctl systemd-run pacman-conf pacman sleep curl pacman-key; do
  ln -s stub "$work/bin/$cmd"
done

sed -e "s|/usr/bin/omarchy-update-pacman-guard|$work/guard|g" \
    -e "s|/usr/local/bin/rex|$work/local-rex|g" \
    -e "s|/run/systemd/system|$work/systemd|g" little-arms.install > "$work/hook"
hook() {
  PATH="$work/bin" SUDO_UID=1000 SUDO_GID=1000 /bin/sh -ec '. "$work/hook"; "$@"' test "$@" >/dev/null
}
hook post_install
mkdir "$work/systemd"
hook post_install
ln -s bin/stub "$work/guard"
for marker in chroot user-rex bin/rex; do
  ln -s "$work/bin/stub" "$work/$marker"
  hook post_install
  rm "$work/$marker"
done
[[ ! -e $work/log ]]
hook post_install
touch "$work/queue-failed"
hook post_install
[[ $(<"$work/log") == $'queued\nqueued' ]]
rm "$work/queue-failed"
: > "$work/log"
hook post_upgrade 0.2.0-3 0.2.0-2
echo "Rex is installed." > "$work/last-message"
hook post_upgrade 0.2.0-3 0.2.0-2
echo "Superlogical's Rex installer changed. Skipping automatic installation." > "$work/last-message"
hook post_upgrade 0.2.0-3 0.2.0-1
ln -s stub "$work/bin/rex"
hook post_upgrade 0.2.0-3 0.2.0-2
rm "$work/bin/rex"
[[ ! -s $work/log ]]
hook post_upgrade 0.2.0-3 0.2.0-2
[[ $(<"$work/log") == queued ]]

# Substitute the key checksum only. The vendor script can change independently.
cat > "$work/installer" <<'EOF'
[[ -z ${REX_PACKAGE_HOST:-} && $# == 0 ]]
pacman-key --add "$work/key"
ln -s stub "$work/bin/rex"
exit 0
EOF
echo test-key > "$work/key"
sed -e 's/EUID != 0/0 != 0/' -e "s|/usr/bin/omarchy-update-pacman-guard|$work/guard|g" \
    -e "/\$2.*sha256sum/s/[a-f0-9]\\{64\\}/$(sha256sum "$work/key" | cut -d' ' -f1)/" \
    install-rex > "$work/helper"
run_helper() {
  : > "$work/log"
  PATH="$work/bin" REX_PACKAGE_HOST=example.invalid /bin/bash "$work/helper" --user
}
run_helper
[[ ! -s $work/log ]]
touch "$work/db/little-arms" "$work/db/rex" "$work/db/db.lck"
run_helper
[[ $(<"$work/log") == unlocked ]]
rm "$work/db/rex"
touch "$work/db/db.lck"
run_helper
[[ $(<"$work/log") == $'unlocked\nfetched\nimported' ]]
rm "$work/bin/rex"
echo '# Upstream update' >> "$work/installer"
run_helper
[[ $(<"$work/log") == $'fetched\nimported' ]]
rm "$work/bin/rex"

touch "$work/partial"
if run_helper; then exit 1; fi
[[ $(<"$work/log") == fetched && ! -e $work/bin/rex ]]
rm "$work/partial"
echo changed > "$work/key"
if run_helper 2>"$work/error"; then exit 1; fi
[[ $(<"$work/log") == fetched && $(<"$work/error") == *"signing key changed"* ]]
echo 'exit 0' > "$work/installer"
if run_helper 2>"$work/error"; then exit 1; fi
[[ $(<"$work/error") == *"without installing Rex"* ]]
: > "$work/installer"
if run_helper 2>"$work/error"; then exit 1; fi
[[ $(<"$work/error") == *"empty or invalid"* ]]
printf '%s\n' 'echo unexpected >> "$work/log"' 'if' > "$work/installer"
if run_helper 2>"$work/error"; then exit 1; fi
[[ $(<"$work/log") == fetched && $(<"$work/error") == *"empty or invalid"* ]]
echo "PASS: Rex setup, targeted retry, installer updates, incomplete downloads and signing key checks"
