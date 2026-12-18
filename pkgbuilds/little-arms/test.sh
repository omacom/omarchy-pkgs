#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"
fixture=$(mktemp -d)
trap 'rm -rf "$fixture"' EXIT
export fixture
mkdir -p "$fixture"/{bin,db,etc/pacman.d}
echo '[options]' > "$fixture/etc/pacman.conf"
echo test-key > "$fixture/key"

# Run the installed helper against a private config, with no system commands
# on PATH beyond the utilities needed to manipulate the fixture.
for cmd in mktemp rm sha256sum cmp cat grep awk install flock; do
  ln -s "$(command -v "$cmd")" "$fixture/bin/"
done
cat > "$fixture/bin/stub" <<'EOF'
#!/bin/bash
set -eu
case ${0##*/} in
  systemd-detect-virt) [[ -e $fixture/chroot ]] ;;
  setpriv) [[ -e $fixture/user-rex ]] ;;
  systemd-run)
    [[ " $* " == *" --no-block "* && " $* " == *" --unit=little-arms-install-rex "* ]]
    [[ ${!#} == /usr/lib/little-arms/install-rex && ! -e $fixture/queue-failed ]]
    echo queued >> "$fixture/log" ;;
  pacman-conf)
    case ${1:-} in
      DBPath) echo "$fixture/db/" ;;
      --repo-list)
        echo core
        if grep -q 'Include = ' "$fixture/etc/pacman.conf"; then echo rex; fi ;;
      *) printf '[options]\nDBPath = %s/db/\n[core]\nServer = https://other.invalid\n' "$fixture" ;;
    esac ;;
  pacman)
    if [[ $1 == "-Qq" ]]; then
      [[ -f $fixture/db/$2 ]]
      exit
    fi
    [[ $1 == "--config" ]]
    grep -Fxq "DBPath = $fixture/db/" "$2"
    grep -Fxq '[rex]' "$2"
    grep -Fxq 'Server = https://pkgs.superlogical.com/rex/arch/stable/$arch' "$2"
    grep -Fxq 'SigLevel = Required DatabaseRequired' "$2"
    if grep -Fq '[core]' "$2"; then exit 1; fi
    shift 2
    case "$*" in
      -Syy) echo sync >> "$fixture/log" ;;
      '-S --needed --noconfirm rex/rex')
        [[ ! -e $fixture/offline ]]
        echo install >> "$fixture/log" ;;
      *) exit 1 ;;
    esac ;;
  sleep) rm "$fixture/db/db.lck"; echo unlocked >> "$fixture/log" ;;
  curl)
    [[ ${!#} == "https://pkgs.superlogical.com/rex/keys/rex.asc" && " $* " == *" --proto =https "* ]]
    echo fetched >> "$fixture/log"
    while [[ $1 != "-o" ]]; do shift; done
    cat "$fixture/key" > "$2" ;;
  pacman-key)
    case "$1" in
      --init) echo init >> "$fixture/log" ;;
      --add) cmp "$fixture/key" "$2"; echo import >> "$fixture/log" ;;
      --lsign-key) [[ $2 == E28636AC71905C6DDE40C1EDFAA6B80F641307A7 ]]; echo sign >> "$fixture/log" ;;
      *) exit 1 ;;
    esac ;;
esac
EOF
chmod +x "$fixture/bin/stub"
for cmd in systemd-detect-virt setpriv systemd-run pacman-conf pacman sleep curl pacman-key; do
  ln -s stub "$fixture/bin/$cmd"
done
sed -e 's/EUID != 0/0 != 0/' -e "s|/usr/bin/omarchy-update-pacman-guard|$fixture/guard|g" \
    -e "s|/etc/pacman|$fixture/etc/pacman|g" \
    -e "/sha256sum/s/[a-f0-9]\\{64\\}/$(sha256sum "$fixture/key" | cut -d' ' -f1)/" \
    install-rex > "$fixture/helper"
run_helper() {
  : > "$fixture/log"
  PATH="$fixture/bin" /bin/bash "$fixture/helper"
}

run_helper
ln -s bin/stub "$fixture/guard"
run_helper
[[ ! -s $fixture/log ]]
touch "$fixture/db/little-arms" "$fixture/db/rex" "$fixture/db/db.lck"
run_helper
[[ $(<"$fixture/log") == unlocked ]]
rm "$fixture/db/rex"

# Failed transactions must not add a broken repo to future pacman runs.
touch "$fixture/offline"
if run_helper; then exit 1; fi
[[ ! -e $fixture/etc/pacman.d/rex.conf && $(<"$fixture/etc/pacman.conf") == '[options]' ]]
rm "$fixture/offline"
run_helper
[[ $(<"$fixture/log") == $'fetched\ninit\nimport\nsign\nsync\ninstall' ]]
run_helper
[[ $(grep -Fxc "Include = $fixture/etc/pacman.d/rex.conf" "$fixture/etc/pacman.conf") == 1 ]]

echo changed > "$fixture/key"
if run_helper 2>"$fixture/error"; then exit 1; fi
[[ $(<"$fixture/log") == fetched && $(<"$fixture/error") == *"signing key changed"* ]]
echo custom > "$fixture/etc/pacman.d/rex.conf"
if run_helper 2>"$fixture/error"; then exit 1; fi
[[ ! -s $fixture/log && $(<"$fixture/etc/pacman.d/rex.conf") == custom ]]
echo "PASS: existing installs, lock handling, signing key, Rex-only sync, failed installs and repository preservation"

# Give a stand-in pacman a real terminal. Its scriptlet gets separate stdin,
# just as it does under libalpm. Only the mock systemd-run is on PATH.
sed -e "s|/usr/bin/omarchy-update-pacman-guard|$fixture/guard|g" \
    -e "s|/usr/local/bin/rex|$fixture/local-rex|g" \
    -e "s|/run/systemd/system|$fixture/systemd|g" little-arms.install > "$fixture/hook"
ln -s /bin/bash "$fixture/pacman"
cat > "$fixture/transaction" <<'EOF'
export PATH="$fixture/bin" SUDO_UID=1000 SUDO_GID=1000
/bin/bash -ec '. "$fixture/hook"; "$@"' hook "${@:2}" </dev/null
exit $?
EOF

hook() {
  local answer=$1 action=${2:-post_install} flags=${3:--S}
  : > "$fixture/log"
  printf '%s' "$answer" | SHELL=/bin/bash timeout 5 script -qec \
    "\"$fixture/pacman\" \"$fixture/transaction\" $flags $action" /dev/null > "$fixture/output"
}
skip() {
  hook $'yes\n' "$@"
  [[ ! -s $fixture/log && $(<"$fixture/output") != *'[y/N]'* ]]
}

skip
mkdir "$fixture/systemd"
for marker in chroot user-rex bin/rex local-rex; do
  ln -s "$fixture/bin/stub" "$fixture/$marker"
  skip
  rm "$fixture/$marker"
done
skip post_install --noconfirm
skip post_install --ask=0
skip 'post_upgrade 0.2.0-4 0.2.0-3'
"$fixture/pacman" "$fixture/transaction" -S post_install </dev/null > "$fixture/output"
[[ ! -s $fixture/log && $(<"$fixture/output") != *'[y/N]'* ]]
for answer in $'\n' $'n\n' $'yesterday\n' ''; do
  hook "$answer"
  [[ ! -s $fixture/log && $(<"$fixture/output") == *'[y/N]'* ]]
done
hook $'y\n'
[[ $(<"$fixture/log") == queued ]]
hook $'Yes\n' 'post_upgrade 0.2.0-3 0.2.0-2'
[[ $(<"$fixture/log") == queued ]]
touch "$fixture/queue-failed"
hook $'Y\n'
[[ $(<"$fixture/output") == *'Could not queue'* ]]
echo "PASS: terminal consent, default No, unattended installs, existing Rex and upgrade from 0.2.0-2"
