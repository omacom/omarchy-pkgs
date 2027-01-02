#!/bin/bash
# Exercise the ARM launcher with a synthetic client, Steam installation and page helper.
set -euo pipefail

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export HOME="$work/home" XDG_DATA_HOME="$work/data" TEST_LIB="$work/lib"
mkdir -p "$work/bin" "$TEST_LIB" "$HOME/.steam" "$HOME/Old Steam" "$XDG_DATA_HOME/Steam/steamrtarm64"
# Expand TEST_LIB only inside the launcher. Never run the real page helper.
# shellcheck disable=SC2016
sed 's|/usr/lib/steam/|"$TEST_LIB"/|g' "$(dirname "$0")/steam.sh" >"$work/launcher"
cat >"$work/bin/id" <<'EOF'
#!/bin/bash
echo 1000
EOF
cat >"$work/bin/getconf" <<'EOF'
#!/bin/bash
echo "$TEST_PAGE_SIZE"
EOF
cat >"$work/bin/tar" <<'EOF'
#!/bin/bash
touch "$HOME/unpacked"
exit 91
EOF
cat >"$TEST_LIB/steam-4k-pages" <<'EOF'
#!/bin/bash
if (( TEST_HELPER_STATUS != 0 )); then
  echo "4K pages unavailable" >&2
  exit "$TEST_HELPER_STATUS"
fi
export TEST_WRAPPED=yes
exec "$@"
EOF
cat >"$XDG_DATA_HOME/Steam/steamrtarm64/steam" <<'EOF'
#!/bin/bash
set -eu
[[ $TEST_WRAPPED == "$TEST_EXPECTED" ]] && (( $# == 2 )) && [[ $1 == "one two" && -z $2 ]] || exit 93
if [[ ! -e $HOME/restarted ]]; then
  touch "$HOME/restarted"
  exit 42
fi
exit 23
EOF
chmod +x "$work/bin/"* "$TEST_LIB/steam-4k-pages" "$XDG_DATA_HOME/Steam/steamrtarm64/steam"
export PATH="$work/bin:/usr/bin" TEST_WRAPPED=no TEST_PAGE_SIZE=16384 TEST_HELPER_STATUS=1
launch() {
  local status=0
  bash "$work/launcher" 'one two' '' 2>"$work/stderr" || status=$?
  (( status == $1 )) || { echo "expected status $1, got $status" >&2; exit 1; }
}

# A failed attempt must not redirect an existing installation or create a new config.
for link in steam root sdkarm64; do
  ln -s "$HOME/Old Steam" "$HOME/.steam/$link"
done
launch 1
grep -q '4K pages unavailable' "$work/stderr"
for link in steam root sdkarm64; do
  [[ $(readlink "$HOME/.steam/$link") == "$HOME/Old Steam" ]] || { echo "changed $link on failure" >&2; exit 1; }
done
[[ ! -e $XDG_DATA_HOME/Steam/config && ! -e $HOME/restarted ]]

echo "unavailable pages leave a moved library and config untouched"

# A fresh home must not even attempt bootstrap.
mkdir "$work/fresh"
HOME="$work/fresh" XDG_DATA_HOME="$work/fresh/data" launch 1
grep -q '4K pages unavailable' "$work/stderr"
[[ ! -e $work/fresh/unpacked && ! -e $work/fresh/data && ! -e $work/fresh/.steam ]]
echo "unavailable pages leave a fresh home untouched"

# Each client start, including a restart, must inherit 4K pages.
export TEST_HELPER_STATUS=0 TEST_EXPECTED=yes
launch 23
[[ -f $XDG_DATA_HOME/Steam/config/config.vdf ]]
[[ -f $HOME/restarted ]]
[[ $(readlink "$HOME/.steam/steam") == "$XDG_DATA_HOME/Steam" ]]

echo "16K host uses the helper for launch and restart, preserving arguments and status"

# On a 4K host a broken or absent helper is irrelevant.
export TEST_PAGE_SIZE=4096 TEST_HELPER_STATUS=1 TEST_EXPECTED=no
launch 23
echo "4K host launches directly"
