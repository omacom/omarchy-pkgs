#!/bin/bash

# The launcher turns off hardware video decoding when Spotify runs on XWayland,
# and passes the flags through unchanged when it runs on Wayland.

set -euo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
test_tmp=$(mktemp -d)
trap 'rm -rf "$test_tmp"' EXIT

cat > "$test_tmp/capture" <<'SH'
#!/bin/bash
printf '<%s>' "$@"
SH
chmod +x "$test_tmp/capture"
sed "s|^exec /opt/spotify/spotify |exec $test_tmp/capture |" "$here/spotify.sh" > "$test_tmp/spotify"

# check NAME FLAGS_FILE_CONTENT EXPECTED [ARG...]
check() {
  local name=$1 flags=$2 expected=$3 actual
  shift 3
  rm -f "$test_tmp/spotify-flags.conf"
  if [[ -n $flags ]]; then
    printf '%s\n' "$flags" > "$test_tmp/spotify-flags.conf"
  fi
  actual=$(XDG_CONFIG_HOME="$test_tmp" bash "$test_tmp/spotify" "$@" | grep -v '^User flags:')
  if [[ $actual != "$expected" ]]; then
    printf 'not ok - %s\nexpected: %s\nactual:   %s\n' "$name" "$expected" "$actual" >&2
    exit 1
  fi
  echo "ok - $name"
}

off="<--disable-accelerated-video-decode>"
x11="--ozone-platform=x11"
wayland="--ozone-platform=wayland"

check "XWayland by default" "" "$off<--uri=spotify:track:x>" --uri=spotify:track:x
check "unrelated flag" "--disable-gpu" "$off<--disable-gpu>"
check "X11 by flag" "$x11" "$off<$x11>"
check "Wayland by flags file" "$wayland" "<$wayland>"
check "Wayland by argument" "" "<$wayland>" "$wayland"
check "a platform hint does not change the platform" "--ozone-platform-hint=auto" "$off<--ozone-platform-hint=auto>"
check "X11 argument over a Wayland file" "$wayland" "$off<$wayland><$x11>" "$x11"
check "Wayland argument over an X11 file" "$x11" "<$x11><$wayland>" "$wayland"
check "Wayland by a single-dash flag" "" "<-ozone-platform=wayland>" -ozone-platform=wayland
