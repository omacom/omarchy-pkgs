#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export work
mkdir "$work/bin" "$work/db"

# Use an isolated PATH so the tests never queue a service or touch pacman.
for cmd in mktemp rm sha256sum; do
  ln -s "$(command -v "$cmd")" "$work/bin/"
done
cat > "$work/bin/stub" <<'EOF'
#!/bin/bash
set -eu
case ${0##*/} in
  systemd-detect-virt) [[ -e $work/chroot ]] ;;
  setpriv) [[ -e $work/user-rex ]] ;;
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
    echo fetched >> "$work/log"
    while [[ $1 != "-o" ]]; do shift; done
    printf '%s\n' "$(<"$work/installer")" > "$2" ;;
  pacman-key) echo imported >> "$work/log" ;;
esac
EOF
chmod +x "$work/bin/stub"
for cmd in systemd-detect-virt setpriv systemd-run pacman-conf pacman sleep curl pacman-key; do
  ln -s stub "$work/bin/$cmd"
done

sed -e "s|/usr/bin/omarchy-update-pacman-guard|$work/guard|g" \
    -e "s|/usr/local/bin/rex|$work/local-rex|g" \
    -e "s|/run/systemd/system|$work/systemd|g" little-arms.install > "$work/hook"
hook() {
  PATH="$work/bin" SUDO_UID=1000 SUDO_GID=1000 /bin/sh -ec '. "$work/hook"; post_install' >/dev/null
}
hook
mkdir "$work/systemd"
hook
ln -s bin/stub "$work/guard"
for marker in chroot user-rex bin/rex; do
  ln -s "$work/bin/stub" "$work/$marker"
  hook
  rm "$work/$marker"
done
[[ ! -e $work/log ]]
hook
touch "$work/queue-failed"
hook
[[ $(<"$work/log") == $'queued\nqueued' ]]

# Substitute offline fixtures for the reviewed downloads in a copy of the helper.
echo 'pacman-key --add "$work/key"' > "$work/installer"
echo test-key > "$work/key"
sed -e 's/EUID != 0/0 != 0/' -e "s|/usr/bin/omarchy-update-pacman-guard|$work/guard|g" \
    -e "/\$installer.*sha256sum/s/[a-f0-9]\\{64\\}/$(sha256sum "$work/installer" | cut -d' ' -f1)/" \
    -e "/\$2.*sha256sum/s/[a-f0-9]\\{64\\}/$(sha256sum "$work/key" | cut -d' ' -f1)/" \
    install-rex > "$work/helper"
run_helper() {
  : > "$work/log"
  PATH="$work/bin" /bin/bash "$work/helper"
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

echo changed > "$work/key"
if run_helper 2>"$work/error"; then exit 1; fi
[[ $(<"$work/log") == fetched && $(<"$work/error") == *"signing key changed"* ]]
echo 'echo unexpected >> "$work/log"' > "$work/installer"
if run_helper 2>"$work/error"; then exit 1; fi
[[ $(<"$work/log") == fetched && $(<"$work/error") == *"installer changed"* ]]
echo "PASS: Rex setup scheduling, lock handling, existing installs and both download checks"
