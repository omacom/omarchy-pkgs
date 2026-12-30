#!/bin/bash
set -euo pipefail

PKG_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
TEST_ROOT=$(mktemp -d)
trap 'rm -rf -- "$TEST_ROOT"' EXIT

assert_eq() {
  local label=$1 expected=$2 actual=$3
  if [[ "$actual" != "$expected" ]]; then
    printf 'FAIL: %s\n--- expected ---\n%s\n--- actual ---\n%s\n' "$label" "$expected" "$actual" >&2
    exit 1
  fi
}

file_stat() { stat -c '%i:%Y:%a' "$1"; }

# Matches pkgbuilds/chromium/chromium.sh flag parsing (xargs tokenizes quotes).
chromium_argv() {
  grep -vE '^[[:space:]]*(#|$)' "$1" | tr -d '\r' | xargs -r printf '%s\n'
}

# Matches pkgbuilds/google-chrome/google-chrome-stable.sh word splitting.
chrome_argv() {
  local flags
  flags=$(grep -v '^#' "$1")
  # shellcheck disable=SC2086
  printf '%s\n' $flags
}

# ==============================================================================
# 1. camera-sleep-hook: --collect, reset-failed, pre stop, no blocking post stop
# ==============================================================================
BIN_DIR="$TEST_ROOT/bin"
CALLS="$TEST_ROOT/calls"
mkdir -p "$BIN_DIR"

cat >"$BIN_DIR/systemctl" <<'STUB'
#!/bin/bash
printf 'systemctl %s\n' "$*" >>"$CALLS"
[[ "${FAIL_FIRST_STOP:-0}" == "1" && "$1" == "stop" && "$2" == "camera-resume.service" ]] && exit 5
exit 0
STUB
cat >"$BIN_DIR/systemd-run" <<'STUB'
#!/bin/bash
printf 'systemd-run %s\n' "$*" >>"$CALLS"
STUB
chmod +x "$BIN_DIR/systemctl" "$BIN_DIR/systemd-run"

: >"$CALLS"
PATH="$BIN_DIR:$PATH" CALLS="$CALLS" FAIL_FIRST_STOP=1 bash "$PKG_DIR/camera-sleep-hook" pre
assert_eq "pre-suspend calls" $'systemctl stop camera-resume.service\nsystemctl stop v4l2-relayd@ipu7.service' "$(cat "$CALLS")"

: >"$CALLS"
PATH="$BIN_DIR:$PATH" CALLS="$CALLS" bash "$PKG_DIR/camera-sleep-hook" post
assert_eq "post-resume first call" "systemctl reset-failed camera-resume.service" "$(head -n1 "$CALLS")"
grep -qE '^systemd-run .*--no-block .*--collect .*--unit=camera-resume ' "$CALLS" \
  || { printf 'FAIL: post systemd-run flags: %s\n' "$(cat "$CALLS")" >&2; exit 1; }
! grep -qx 'systemctl stop camera-resume.service' "$CALLS" \
  || { printf 'FAIL: post must not run blocking stop\n' >&2; exit 1; }

# ==============================================================================
# 2. intel-ipu7-camera.install: browser flag add / remove across shipped launchers
# ==============================================================================
install_script=$(<"$PKG_DIR/intel-ipu7-camera.install")
install_script=${install_script//\/usr\/bin\/runuser/fixture_runuser}
# shellcheck source=/dev/null
source /dev/stdin <<<"$install_script"

fixture_runuser() { shift 3; "$@"; }
id() { return 0; }
run_add() { _add_pipewire_camera "$1" "fixture-user"; }
run_remove() { _remove_pipewire_camera "$1" "fixture-user"; }

CONF="$TEST_ROOT/chromium-flags.conf"
BRAVE_CONF="$TEST_ROOT/brave-flags.conf"
CHROME_CONF="$TEST_ROOT/chrome-flags.conf"

# 2a. Empty file, 0444 mode preservation, unchanged inode/mtime preservation, no-newline file
: >"$CONF"
chmod 444 "$CONF"
run_add "$CONF"
assert_eq "empty 0444 add" "--enable-features=WebRtcPipeWireCamera" "$(cat "$CONF")"
assert_eq "0444 mode preserved on add" "444" "$(stat -c %a "$CONF")"
touch -d "2020-01-01 00:00:00 UTC" "$CONF"
before_stat=$(file_stat "$CONF")
run_add "$CONF"
assert_eq "unchanged add preserves stat" "$before_stat" "$(file_stat "$CONF")"
run_remove "$CONF"
assert_eq "empty 0444 remove" "" "$(cat "$CONF")"
assert_eq "0444 mode preserved on remove" "444" "$(stat -c %a "$CONF")"
touch -d "2020-01-01 00:00:00 UTC" "$CONF"
before_stat=$(file_stat "$CONF")
run_remove "$CONF"
assert_eq "unchanged remove preserves stat" "$before_stat" "$(file_stat "$CONF")"
chmod 644 "$CONF"

printf '%s' '--ozone-platform=wayland' >"$CONF"
run_add "$CONF"
assert_eq "no-newline add" $'--ozone-platform=wayland\n--enable-features=WebRtcPipeWireCamera' "$(cat "$CONF")"
run_remove "$CONF"
assert_eq "no-newline remove" "--ozone-platform=wayland" "$(cat "$CONF")"

# 2b. Chromium (xargs) switch layouts: repeated lines, same-line switches, quoted forms, * default, -- terminator
check_roundtrip() {
  local file=$1 label=$2 orig=$3 after_add=$4 after_rm=${5:-$3}
  printf '%s\n' "$orig" >"$file"
  run_add "$file"
  assert_eq "$label (add)" "$after_add" "$(cat "$file")"
  touch -d "2020-01-01 00:00:00 UTC" "$file"
  before_stat=$(file_stat "$file")
  run_add "$file"
  assert_eq "$label (idempotent stat)" "$before_stat" "$(file_stat "$file")"
  run_remove "$file"
  assert_eq "$label (remove)" "$after_rm" "$(cat "$file")"
}

check_roundtrip "$CONF" "existing single" \
  '--enable-features=WaylandWindowDecorations' \
  '--enable-features=WebRtcPipeWireCamera,WaylandWindowDecorations'
check_roundtrip "$CONF" "repeated lines" \
  $'--enable-features=Foo,WebRtcPipeWireCamera\n--enable-features=Bar' \
  $'--enable-features=Foo,WebRtcPipeWireCamera\n--enable-features=WebRtcPipeWireCamera,Bar' \
  $'--enable-features=Foo\n--enable-features=Bar'
check_roundtrip "$CONF" "two switches on one line" \
  '--enable-features=WebRtcPipeWireCamera --enable-features=Bar' \
  '--enable-features=WebRtcPipeWireCamera --enable-features=WebRtcPipeWireCamera,Bar' \
  '--enable-features=Bar'
check_roundtrip "$CONF" "empty enable-features" \
  '--enable-features= --ozone-platform=wayland' \
  $'--enable-features= --ozone-platform=wayland\n--enable-features=WebRtcPipeWireCamera' \
  '--enable-features= --ozone-platform=wayland'
check_roundtrip "$CONF" "empty enable-features override after Vulkan" \
  $'--enable-features=Vulkan\n--enable-features=' \
  $'--enable-features=WebRtcPipeWireCamera,Vulkan\n--enable-features=\n--enable-features=WebRtcPipeWireCamera' \
  $'--enable-features=Vulkan\n--enable-features='
check_roundtrip "$CONF" "comma-only enable-features override after Vulkan" \
  $'--enable-features=Vulkan\n--enable-features=,' \
  $'--enable-features=WebRtcPipeWireCamera,Vulkan\n--enable-features=,\n--enable-features=WebRtcPipeWireCamera' \
  $'--enable-features=Vulkan\n--enable-features=,'
check_roundtrip "$CONF" "quoted spaced features" \
  '--enable-features="Foo, Bar"' \
  '--enable-features=WebRtcPipeWireCamera,"Foo, Bar"'
check_roundtrip "$CONF" "whole-arg double-quoted" \
  '"--enable-features=Foo"' \
  '"--enable-features=WebRtcPipeWireCamera,Foo"'
check_roundtrip "$CONF" "whole-arg single-quoted" \
  "'--enable-features=Foo'" \
  "'--enable-features=WebRtcPipeWireCamera,Foo'"
check_roundtrip "$CONF" "explicit * default, trial, and group preserved" \
  $'--enable-features="*WebRtcPipeWireCamera <CameraTrial,Vulkan"\n--enable-features=*WebRtcPipeWireCamera.CameraGroup,Vulkan' \
  $'--enable-features="*WebRtcPipeWireCamera <CameraTrial,Vulkan"\n--enable-features=*WebRtcPipeWireCamera.CameraGroup,Vulkan'
check_roundtrip "$CONF" "insert before -- terminator" \
  $'--ozone-platform=wayland\n--\nhttps://example.org/' \
  $'--ozone-platform=wayland\n--enable-features=WebRtcPipeWireCamera\n--\nhttps://example.org/'

# Unmatched quote in Chromium without earlier switch inserts fallback before broken line
printf '%s\n' "--user-agent=Bob's" >"$CONF"
run_add "$CONF"
assert_eq "chromium fallback before unmatched quote" $'--enable-features=WebRtcPipeWireCamera\n--user-agent=Bob\'s' "$(cat "$CONF")"
assert_eq "chromium xargs sees fallback before unmatched quote" "--enable-features=WebRtcPipeWireCamera"   "$(chromium_argv "$CONF" 2>/dev/null || true)"

# Unmatched quote suffix in Chromium still updates earlier completed switch on same line
printf '%s\n' "--enable-features=Vulkan --user-agent=Bob's" >"$CONF"
run_add "$CONF"
assert_eq "chromium earlier switch updated before unmatched quote" \
  "--enable-features=WebRtcPipeWireCamera,Vulkan --user-agent=Bob's" "$(cat "$CONF")"

# Chromium splits unquoted space and preserves startup URL after trailing comma
printf '%s\n' '--enable-features=Vulkan, WebRtcPipeWireCamera' >"$CONF"
run_add "$CONF"
assert_eq "chromium unquoted space add" \
  $'--enable-features=WebRtcPipeWireCamera,Vulkan,\nWebRtcPipeWireCamera' "$(chromium_argv "$CONF")"

printf '%s\n' '--enable-features=WebRtcPipeWireCamera, https://example.org/' >"$CONF"
run_remove "$CONF"
assert_eq "chromium startup URL survives remove" "https://example.org/" "$(cat "$CONF")"

# Trailing backslash line continuation in Chromium bails cleanly without modifying the file
printf '%s\n' "--user-agent=Example\\" '--enable-features=Vulkan' >"$CONF"
touch -d "2020-01-01 00:00:00 UTC" "$CONF"
before_stat=$(file_stat "$CONF")
run_add "$CONF"
assert_eq "trailing backslash bails untouched" "$before_stat" "$(file_stat "$CONF")"

# Space-separated trailing backslash continuation still edits the next line cleanly
printf '%s\n' "--ozone-platform=wayland \\" '--enable-features=Vulkan' >"$CONF"
run_add "$CONF"
assert_eq "spaced trailing backslash add" $'--ozone-platform=wayland \\\n--enable-features=WebRtcPipeWireCamera,Vulkan' "$(cat "$CONF")"
run_remove "$CONF"
assert_eq "spaced trailing backslash remove" $'--ozone-platform=wayland \\\n--enable-features=Vulkan' "$(cat "$CONF")"

# Bare --enable-features (no '=') stays intact with camera switch appended after it for clean round-trip
check_roundtrip "$CONF" "bare enable-features override" \
  $'--enable-features=Vulkan\n--enable-features' \
  $'--enable-features=WebRtcPipeWireCamera,Vulkan\n--enable-features\n--enable-features=WebRtcPipeWireCamera' \
  $'--enable-features=Vulkan\n--enable-features'

# Bare/empty switch sharing a line with -- or unmatched quote inserts inline and stays idempotent
check_roundtrip "$CONF" "bare enable-features with same-line --" \
  $'--enable-features\t  -- https://example.org/' \
  $'--enable-features --enable-features=WebRtcPipeWireCamera\t  -- https://example.org/'
check_roundtrip "$CONF" "bare enable-features with same-line unmatched quote" \
  "--enable-features --user-agent=Bob's" \
  "--enable-features --enable-features=WebRtcPipeWireCamera --user-agent=Bob's"

# Overridden --disable-features= uses last switch (Chromium precedence)
check_roundtrip "$CONF" "overridden disable-features enables camera" \
  $'--disable-features=WebRtcPipeWireCamera\n--disable-features=OtherFeature' \
  $'--disable-features=WebRtcPipeWireCamera\n--disable-features=OtherFeature\n--enable-features=WebRtcPipeWireCamera'

# Form-feed whitespace before switch or inside feature list is handled consistently
printf '%s\n' $'\f--enable-features=Vulkan' >"$CONF"
run_add "$CONF"
assert_eq "form-feed leading switch add" $'\f--enable-features=WebRtcPipeWireCamera,Vulkan' "$(cat "$CONF")"
printf '%s\n' $'--enable-features="Vulkan,\fWebRtcPipeWireCamera"' >"$CONF"
run_remove "$CONF"
assert_eq "form-feed padded feature remove" '--enable-features="Vulkan"' "$(cat "$CONF")"
printf '%s\n' $'--user-agent=Example\f--enable-features=Vulkan' >"$CONF"
run_add "$CONF"
assert_eq "embedded form-feed not split in xargs" \
  $'--user-agent=Example\f--enable-features=Vulkan\n--enable-features=WebRtcPipeWireCamera' "$(cat "$CONF")"
printf '%s\n' $'--enable-features=Vulkan,\fWebRtcPipeWireCamera' >"$CONF"
touch -d "2020-01-01 00:00:00 UTC" "$CONF"
before_stat=$(file_stat "$CONF")
run_add "$CONF"
assert_eq "unquoted form-feed already-enabled untouched" "$before_stat" "$(file_stat "$CONF")"
run_remove "$CONF"
assert_eq "unquoted form-feed feature remove" "--enable-features=Vulkan" "$(cat "$CONF")"

# Escaped comma in Chromium feature list and single-dash switches
printf '%s\n' '--enable-features=Vulkan\,WebRtcPipeWireCamera' '-enable-features=Vulkan,WebRtcPipeWireCamera' >"$CONF"
run_remove "$CONF"
assert_eq "escaped comma & single-dash remove" $'--enable-features=Vulkan\n-enable-features=Vulkan' "$(cat "$CONF")"

printf '%s\n' '-disable-features=WebRtcPipeWireCamera' >"$CONF"
touch -d "2020-01-01 00:00:00 UTC" "$CONF"
before_stat=$(file_stat "$CONF")
run_add "$CONF"
assert_eq "single-dash disable respected" "$before_stat" "$(file_stat "$CONF")"

# Removing first switch before '#' must not turn surviving flags into a comment line
printf '%s\n' '--enable-features=WebRtcPipeWireCamera # --ozone-platform=wayland' >"$CONF"
run_remove "$CONF"
assert_eq "chromium surviving # line stays live" $'#\n--ozone-platform=wayland' "$(chromium_argv "$CONF")"
printf '%s\n' $'--enable-features=WebRtcPipeWireCamera \f# --ozone-platform=wayland' >"$CONF"
run_remove "$CONF"
assert_eq "chromium surviving form-feed # line stays live" $'#\n--ozone-platform=wayland' "$(chromium_argv "$CONF")"
printf '%s\n' "--enable-features=WebRtcPipeWireCamera #foo's" >"$CONF"
run_remove "$CONF"
assert_eq "chromium surviving broken # tail stays live" "\"\"#foo's" "$(cat "$CONF")"
printf '%s\n' "--enable-features=Vulkan -- https://example.org/\\" " https://example.net/" >"$CONF"
run_add "$CONF"
assert_eq "positional trailing backslash after -- does not block add" \
  $'--enable-features=WebRtcPipeWireCamera,Vulkan -- https://example.org/\\\n https://example.net/' "$(cat "$CONF")"
run_remove "$CONF"
assert_eq "positional trailing backslash after -- does not block remove" \
  $'--enable-features=Vulkan -- https://example.org/\\\n https://example.net/' "$(cat "$CONF")"
printf '%s\n' $'--enable-features=Vulkan "-- " https://example.org/\\' ' https://example.net/' >"$CONF"
run_add "$CONF"
assert_eq "quoted padded -- terminator stops scanning before trailing backslash" \
  $'--enable-features=WebRtcPipeWireCamera,Vulkan "-- " https://example.org/\\\n https://example.net/' "$(cat "$CONF")"
printf '%s\n' '--enable-features=Vulkan' '--enable-features=WebRtcPipeWireCamera' >"$CONF"
run_remove "$CONF"
assert_eq "remove keeps empty override instead of reactivating earlier switch" \
  $'--enable-features=Vulkan\n--enable-features=' "$(cat "$CONF")"
printf '%s\n' '--disable-features=WebRtcPipeWireCamera.CameraGroup' >"$CONF"
run_add "$CONF"
assert_eq "dotted disable-features suffix does not falsely opt out" \
  $'--disable-features=WebRtcPipeWireCamera.CameraGroup\n--enable-features=WebRtcPipeWireCamera' "$(cat "$CONF")"
printf '%s\n' '--disable-features="WebRtcPipeWireCamera <CameraTrial"' >"$CONF"
run_add "$CONF"
assert_eq "disable-features space before trial does not falsely opt out" \
  $'--disable-features="WebRtcPipeWireCamera <CameraTrial"\n--enable-features=WebRtcPipeWireCamera' "$(cat "$CONF")"
# Explicit UTF-8 locale checks: U+2003 is not an ASCII terminator, but matches locale-aware '#' filter
utf8_locale=$(locale -a 2>/dev/null | grep -iEm1 '^(C|en_US)\.utf-?8$' || true)
if [[ -n "$utf8_locale" ]]; then
  printf '%s\n' $'"\xe2\x80\x83--"' '--enable-features=Vulkan' >"$CONF"
  LC_ALL="$utf8_locale" run_add "$CONF"
  assert_eq "Unicode space before -- is not a terminator" \
    $'"\xe2\x80\x83--"\n--enable-features=WebRtcPipeWireCamera,Vulkan' "$(cat "$CONF")"
  printf '%s\n' $'--enable-features=WebRtcPipeWireCamera \xe2\x80\x83# --ozone-platform=wayland' >"$CONF"
  LC_ALL=C run_remove "$CONF"
  assert_eq "Unicode space before surviving # stays live across C/UTF-8 locales" \
    $'\xe2\x80\x83#\n--ozone-platform=wayland' "$(LC_ALL="$utf8_locale" chromium_argv "$CONF")"
  printf '%s\n' $'\xe2\x80\x83# --enable-features=Vulkan --disable-gpu' >"$CONF"
  LC_ALL=C run_add "$CONF"
  LC_ALL=C run_remove "$CONF"
  assert_eq "Unicode-indented comment stays a comment across C/UTF-8 locales" \
    "" "$(LC_ALL="$utf8_locale" chromium_argv "$CONF" || true)"
fi
printf '%s\n' $'--enable-features=Vulkan,WebRtcPipeWireCamera\\' >"$CONF"
run_remove "$CONF"
assert_eq "final-line escaped newline removes camera feature" "--enable-features=Vulkan" "$(cat "$CONF")"
printf '%s\n' $'--\\' 'https://example.org/ --disable-features=WebRtcPipeWireCamera' >"$CONF"
touch -d "2020-01-01 00:00:00 UTC" "$CONF"
before_stat=$(file_stat "$CONF")
run_add "$CONF"
assert_eq "--\\ continuation bails untouched" "$before_stat" "$(file_stat "$CONF")"
printf '%s\n' $'--ozone-platform=wayland\\' >"$CONF"
touch -d "2020-01-01 00:00:00 UTC" "$CONF"
before_stat=$(file_stat "$CONF")
run_add "$CONF"
assert_eq "final-line escaped newline add bails untouched" "$before_stat" "$(file_stat "$CONF")"

printf '%s\n' '--enable-features=WebRtcPipeWireCamera # --ozone-platform=wayland' >"$CHROME_CONF"
run_remove "$CHROME_CONF"
assert_eq "chrome surviving # line stays live" $'#\n--ozone-platform=wayland' "$(chrome_argv "$CHROME_CONF")"

# 2c. Brave (whole-line), Chrome (word-split, literal quotes, ^# only), and CRLF configs
check_roundtrip "$BRAVE_CONF" "brave spaced features" \
  '--enable-features=Foo, Bar' \
  '--enable-features=WebRtcPipeWireCamera,Foo, Bar'
check_roundtrip "$BRAVE_CONF" "brave indented switch" \
  '  --enable-features=Foo' \
  '  --enable-features=WebRtcPipeWireCamera,Foo'

printf '%s\n' '--enable-features=Foo, WebRtcPipeWireCamera' >"$BRAVE_CONF"
touch -d "2020-01-01 00:00:00 UTC" "$BRAVE_CONF"
before_stat=$(file_stat "$BRAVE_CONF")
run_add "$BRAVE_CONF"
assert_eq "brave spaced already-enabled untouched" "$before_stat" "$(file_stat "$BRAVE_CONF")"

printf '%s\n' '--disable-features=Bar, WebRtcPipeWireCamera' >"$BRAVE_CONF"
touch -d "2020-01-01 00:00:00 UTC" "$BRAVE_CONF"
before_stat=$(file_stat "$BRAVE_CONF")
run_add "$BRAVE_CONF"
assert_eq "brave spaced disable untouched" "$before_stat" "$(file_stat "$BRAVE_CONF")"

printf '%s\n' '--enable-features="WebRtcPipeWireCamera,Vulkan"' >"$CHROME_CONF"
run_add "$CHROME_CONF"
assert_eq "chrome literal-quote add" \
  '--enable-features=WebRtcPipeWireCamera,"WebRtcPipeWireCamera,Vulkan"' "$(chrome_argv "$CHROME_CONF")"

printf '%s\n' '--disable-features="WebRtcPipeWireCamera",Vulkan' >"$BRAVE_CONF"
run_add "$BRAVE_CONF"
assert_eq "brave literal-quote disable not false opt-out" \
  $'--disable-features="WebRtcPipeWireCamera",Vulkan\n--enable-features=WebRtcPipeWireCamera' "$(cat "$BRAVE_CONF")"

printf '%s\n' "--enable-features=Foo --user-agent=Bob's" >"$CHROME_CONF"
run_add "$CHROME_CONF"
assert_eq "chrome apostrophe preserves Foo" \
  "--enable-features=WebRtcPipeWireCamera,Foo --user-agent=Bob's" "$(cat "$CHROME_CONF")"

# Chrome filters only column-1 #, so indented # line passes its switch to Chrome
printf '%s\n' '  # --enable-features=Foo' >"$CHROME_CONF"
run_add "$CHROME_CONF"
assert_eq "chrome indented hash switch add" '  # --enable-features=WebRtcPipeWireCamera,Foo' "$(cat "$CHROME_CONF")"
run_remove "$CHROME_CONF"
assert_eq "chrome indented hash switch remove" '  # --enable-features=Foo' "$(cat "$CHROME_CONF")"

# Brave padded -- terminator and Chrome embedded CR preservation
printf '%s\n' $'-- \t' 'https://example.org/' >"$BRAVE_CONF"
run_add "$BRAVE_CONF"
assert_eq "brave padded -- terminator" $'--enable-features=WebRtcPipeWireCamera\n-- \t\nhttps://example.org/' "$(cat "$BRAVE_CONF")"

printf '%s\n' $'--enable-features=WebRtcPipeWireCamera --user-data-dir=/home/me/Test\rProfile' >"$CHROME_CONF"
run_remove "$CHROME_CONF"
assert_eq "chrome embedded CR preserved" $'--user-data-dir=/home/me/Test\rProfile' "$(cat "$CHROME_CONF")"

# CRLF round-trip across all three launchers (including pkgrel<=4 Foo\r,WebRtcPipeWireCamera)
for f in "$CONF" "$BRAVE_CONF" "$CHROME_CONF"; do
  printf '%s\r\n' '--enable-features=Foo,WebRtcPipeWireCamera' >"$f"
  touch -d "2020-01-01 00:00:00 UTC" "$f"
  before_stat=$(file_stat "$f")
  run_add "$f"
  assert_eq "CRLF already-enabled untouched ($f)" "$before_stat" "$(file_stat "$f")"
  run_remove "$f"
  assert_eq "CRLF remove ($f)" "--enable-features=Foo" "$(cat "$f")"
done
printf '%s\n' $'--enable-features=Foo\r,WebRtcPipeWireCamera' >"$CONF"
run_remove "$CONF"
assert_eq "legacy CRLF remove" "--enable-features=Foo" "$(cat "$CONF")"

# 2d. Healing old pkgrel<=4 ",,WebRtcPipeWireCamera " damage only inside real switches
printf '%s\n' '--enable-features=Foo,,WebRtcPipeWireCamera Bar' >"$BRAVE_CONF"
run_add "$BRAVE_CONF"
assert_eq "heal brave damaged add" '--enable-features=WebRtcPipeWireCamera,Foo, Bar' "$(cat "$BRAVE_CONF")"
run_remove "$BRAVE_CONF"
assert_eq "heal brave damaged remove" '--enable-features=Foo, Bar' "$(cat "$BRAVE_CONF")"

printf '%s\n' '--enable-features="Foo,,WebRtcPipeWireCamera Bar"' >"$CONF"
run_remove "$CONF"
assert_eq "heal chromium damaged remove" '--enable-features="Foo, Bar"' "$(cat "$CONF")"

printf '%s\n' '--user-agent="Acme --enable-features=Foo,,WebRtcPipeWireCamera Bar"' >"$CONF"
orig=$(cat "$CONF")
run_add "$CONF"
assert_eq "heal never mutates unrelated user-agent" "$orig"$'\n--enable-features=WebRtcPipeWireCamera' "$(cat "$CONF")"

# 2e. Removal positions, trailing comma empty-switch drop, mixed/adjacent quotes, and escaped quotes
printf '%s\n' \
  '--enable-features=PipeWireCamera,WebRtcPipeWireCamera' \
  '--enable-features=WebRtcPipeWireCamera,' \
  '--enable-features="WebRtcPipeWireCamera,"' \
  '--enable-features=WebRtcPipeWireCamera --user-agent="A  B"' \
  '--enable-features=WebRtcPipeWireCamera,WaylandWindowDecorations' \
  '--enable-features=Foo,WebRtcPipeWireCamera,Bar' \
  '--enable-features="WebRtcPipeWireCamera,Foo"' \
  '--enable-features="WebRtcPipeWireCamera,PipeWireCamera",Foo' \
  '"--enable-features=WebRtcPipeWireCamera",Foo' \
  '--enable-features=Foo,"WebRtcPipeWireCamera,PipeWireCamera",Bar' >"$CONF"
run_remove "$CONF"
assert_eq "removal positions" \
  $'--user-agent="A  B"\n--enable-features=WaylandWindowDecorations\n--enable-features=Foo,Bar\n--enable-features="Foo"\n--enable-features=Foo\n"--enable-features="Foo\n--enable-features=Foo,Bar' \
  "$(cat "$CONF")"

printf '%s\n' \
  '--enable-features="Vulkan,"'\''WebRtcPipeWireCamera'\'',WaylandWindowDecorations' \
  '--enable-features=Vulkan,"WebRtcPipeWireCamera,PipeWireCamera"' \
  '--enable-features=Foo:param/a\"b,WebRtcPipeWireCamera' \
  '--ozone-platform=wayland' >"$CONF"
run_remove "$CONF"
assert_eq "mixed/adjacent/escaped quotes preserved for chromium xargs" \
  $'--enable-features=Vulkan,WaylandWindowDecorations\n--enable-features=Vulkan\n--enable-features=Foo:param/a"b\n--ozone-platform=wayland' \
  "$(chromium_argv "$CONF")"

# 2f. Quoted unrelated args, comments, explicit opt-outs, and symlinks
printf '%s\n' \
  '  # --enable-features=Foo' \
  '# --disable-features=WebRtcPipeWireCamera' \
  '--user-agent="A --enable-features=Foo --disable-features=WebRtcPipeWireCamera B"' \
  '--disable-features=MyWebRtcPipeWireCamera,WebRtcPipeWireCamera2' >"$CONF"
orig=$(cat "$CONF")
run_add "$CONF"
assert_eq "unrelated quoted/commented add" "$orig"$'\n--enable-features=WebRtcPipeWireCamera' "$(cat "$CONF")"
run_remove "$CONF"
assert_eq "unrelated quoted/commented remove" "$orig" "$(cat "$CONF")"

for disable_case in \
  '--disable-features=WebRtcPipeWireCamera' \
  '--disable-features="Foo, WebRtcPipeWireCamera"' \
  "'--disable-features=WebRtcPipeWireCamera'" \
  $'--enable-features=WaylandWindowDecorations\n"--disable-features=WebRtcPipeWireCamera"'
do
  printf '%s\n' "$disable_case" >"$CONF"
  touch -d "2020-01-01 00:00:00 UTC" "$CONF"
  before_stat=$(file_stat "$CONF")
  run_add "$CONF"
  assert_eq "disable-features add untouched" "$disable_case" "$(cat "$CONF")"
  assert_eq "disable-features stat untouched" "$before_stat" "$(file_stat "$CONF")"
done

REAL_TARGET="$TEST_ROOT/real-target.conf"
SYMLINK_CONF="$TEST_ROOT/symlink.conf"
printf '%s\n' '--enable-features=Foo' >"$REAL_TARGET"
ln -s "$REAL_TARGET" "$SYMLINK_CONF"
run_add "$SYMLINK_CONF"
assert_eq "symlink untouched on add" "--enable-features=Foo" "$(cat "$REAL_TARGET")"
printf '%s\n' '--enable-features=WebRtcPipeWireCamera' >"$REAL_TARGET"
run_remove "$SYMLINK_CONF"
assert_eq "symlink untouched on remove" "--enable-features=WebRtcPipeWireCamera" "$(cat "$REAL_TARGET")"

# ==============================================================================
# 3. camera-wireplumber-refresh: active user instances + MAINPID liveness guard
# ==============================================================================
REFRESH="$PKG_DIR/camera-wireplumber-refresh"

cat >"$BIN_DIR/sleep" <<'STUB'
#!/bin/bash
printf 'sleep %s\n' "$*" >>"$CALLS"
STUB
cat >"$BIN_DIR/systemctl" <<'STUB'
#!/bin/bash
printf 'systemctl %s\n' "$*" >>"$CALLS"
if [[ "$1" == "list-units" ]]; then
  printf '%s\n' "${MANAGERS:-}"
  exit "${LIST_RC:-0}"
fi
[[ "$*" == *"--machine=${FAIL_UID:-none}@.host"* ]] && exit 1
exit 0
STUB
chmod +x "$BIN_DIR/sleep" "$BIN_DIR/systemctl"

# 3a. Non-1000 & multi-user with failing UID and malformed line
: >"$CALLS"
PATH="$BIN_DIR:$PATH" CALLS="$CALLS" FAIL_UID=1000 \
  MANAGERS=$'user@1000.service loaded active running\ninvalid.service loaded active running\nuser@1001.service loaded active running' \
  bash "$REFRESH"
assert_eq "multi-user refresh" $'sleep 2\nsystemctl list-units user@*.service --state=running --no-legend --plain\nsystemctl --user --no-block --machine=1000@.host try-restart wireplumber.service\nsystemctl --user --no-block --machine=1001@.host try-restart wireplumber.service' "$(cat "$CALLS")"

# 3b. Empty managers and failing list-units both exit 0 cleanly
: >"$CALLS"
PATH="$BIN_DIR:$PATH" CALLS="$CALLS" MANAGERS="" bash "$REFRESH"
assert_eq "empty managers" $'sleep 2\nsystemctl list-units user@*.service --state=running --no-legend --plain' "$(cat "$CALLS")"

: >"$CALLS"
PATH="$BIN_DIR:$PATH" CALLS="$CALLS" LIST_RC=1 bash "$REFRESH"
assert_eq "list-units failure" $'sleep 2\nsystemctl list-units user@*.service --state=running --no-legend --plain' "$(cat "$CALLS")"

# 3c. Dead MAINPID skips WirePlumber restart (mitigates #2507); live MAINPID proceeds
: >"$CALLS"
(exit 0) & dead_pid=$!; wait "$dead_pid"
PATH="$BIN_DIR:$PATH" CALLS="$CALLS" MAINPID="$dead_pid" MANAGERS="user@1001.service loaded active running" bash "$REFRESH"
assert_eq "dead MAINPID skips refresh" "sleep 2" "$(cat "$CALLS")"

: >"$CALLS"
PATH="$BIN_DIR:$PATH" CALLS="$CALLS" MAINPID="$$" MANAGERS="user@1001.service loaded active running" bash "$REFRESH"
assert_eq "live MAINPID runs refresh" $'sleep 2\nsystemctl list-units user@*.service --state=running --no-legend --plain\nsystemctl --user --no-block --machine=1001@.host try-restart wireplumber.service' "$(cat "$CALLS")"

# ==============================================================================
# 4. camera-init.service: must not block graphical.target
# ==============================================================================
[[ -f "$PKG_DIR/camera-init.service" ]] \
  || { printf 'FAIL: camera-init.service missing\n' >&2; exit 1; }
! grep -Eq '^[[:space:]]*Before=(.*[[:space:]])?graphical\.target([[:space:]]|$)' "$PKG_DIR/camera-init.service" \
  || { printf 'FAIL: camera-init.service must not order Before=graphical.target\n' >&2; exit 1; }

# ==============================================================================
# 5. camera-videosrc-init: IMX471 swap on Lunar Lake only, rotation by bridge
# ==============================================================================
VIDEOSRC_INIT="$PKG_DIR/camera-videosrc-init"
PACKAGED_VIDEOSRC=$(sed -n 's/^VIDEOSRC="\(.*\)"$/\1/p' "$PKG_DIR/v4l2-relayd-ipu7.conf")
[[ $PACKAGED_VIDEOSRC == "icamerasrc device-name=ov08x40-uf "*"videoflip method=rotate-180"* ]] ||
  { printf 'FAIL: packaged VIDEOSRC changed shape: %s\n' "$PACKAGED_VIDEOSRC" >&2; exit 1; }
IMX471_VIDEOSRC=${PACKAGED_VIDEOSRC/device-name=ov08x40-uf/device-name=imx471-uf}
VIDEOSRC_SYS="$TEST_ROOT/videosrc-sys"
VIDEOSRC_ENV="$TEST_ROOT/videosrc.env"

# A board: IPU PCI ids (645d Lunar Lake, b05d Panther Lake), bridge ACPI ids,
# and the subdevs the kernel registered.
videosrc_board() {
  rm -rf "$VIDEOSRC_SYS"
  mkdir -p "$VIDEOSRC_SYS/bus/acpi/devices" "$VIDEOSRC_SYS/bus/pci/devices" "$VIDEOSRC_SYS/class/video4linux"
  local i=0 name
  for name in "$@"; do
    case $name in
      0x*)
        mkdir -p "$VIDEOSRC_SYS/bus/pci/devices/0000:00:05.0"
        printf '0x8086\n' >"$VIDEOSRC_SYS/bus/pci/devices/0000:00:05.0/vendor"
        printf '%s\n' "$name" >"$VIDEOSRC_SYS/bus/pci/devices/0000:00:05.0/device"
        ;;
      INTC*) mkdir -p "$VIDEOSRC_SYS/bus/acpi/devices/$name:00" ;;
      *)
        mkdir -p "$VIDEOSRC_SYS/class/video4linux/v4l-subdev$i"
        printf '%s\n' "$name" >"$VIDEOSRC_SYS/class/video4linux/v4l-subdev$i/name"
        i=$((i + 1))
        ;;
    esac
  done
}

# Prints the VIDEOSRC the relay will use: the override when one was written,
# the configured one otherwise.
videosrc_run() {
  echo stale >"$VIDEOSRC_ENV"
  VIDEOSRC=${1:-$PACKAGED_VIDEOSRC} IPU7_SYSFS="$VIDEOSRC_SYS" IPU7_VIDEOSRC_ENV="$VIDEOSRC_ENV" \
    bash "$VIDEOSRC_INIT"
  if [[ -e $VIDEOSRC_ENV ]]; then
    (set -a; source "$VIDEOSRC_ENV"; printf '%s\n' "$VIDEOSRC")
  else
    printf '%s\n' "${1:-$PACKAGED_VIDEOSRC}"
  fi
}

# ThinkPad X9 Gen 1: IMX471 on Lunar Lake without the CVS bridge, mounted
# inverted (camera_sensor_rotation = 180), so the rotation stays.
videosrc_board 0x645d "Intel IPU7 CSI2 0" "imx471 0-0010" INTC1069
assert_eq "videosrc: Lunar Lake IMX471 swaps the packaged camera" "$IMX471_VIDEOSRC" "$(videosrc_run)"

# Panther Lake XPS: ov08x40 behind CVS, as packaged, so nothing is written.
videosrc_board 0xb05d "Intel IPU7 CSI2 0" "Intel CVS" "ov08x40 0-0036" INTC10E1
assert_eq "videosrc: Panther Lake ov08x40 unchanged" "$PACKAGED_VIDEOSRC" "$(videosrc_run)"
[[ ! -e $VIDEOSRC_ENV ]] || { echo "FAIL: videosrc: override written with nothing to change" >&2; exit 1; }

# An IMX471 off Lunar Lake keeps the packaged camera: imx471-uf there is a
# different HAL profile than the one this swap is for.
videosrc_board 0xb05d "imx471 0-0010" INTC10E1
assert_eq "videosrc: Panther Lake IMX471 unchanged" "$PACKAGED_VIDEOSRC" "$(videosrc_run)"

# Two sensors: with an ov08x40 bound the packaged camera exists, so it stays.
videosrc_board 0x645d "imx471 0-0010" "ov08x40 1-0036" INTC1069
assert_eq "videosrc: two sensors keep the packaged camera" "$PACKAGED_VIDEOSRC" "$(videosrc_run)"

# A custom pipeline names its own camera and is left alone.
videosrc_board 0x645d "imx471 0-0010" INTC1069
CUSTOM_VIDEOSRC="icamerasrc device-name=ov13b10-uf ! videoconvert"
assert_eq "videosrc: explicit camera choice kept" "$CUSTOM_VIDEOSRC" "$(videosrc_run "$CUSTOM_VIDEOSRC")"
CUSTOM_VIDEOSRC="videotestsrc ! icamerasrc device-name=ov08x40-uf"
assert_eq "videosrc: custom pipeline kept" "$CUSTOM_VIDEOSRC" "$(videosrc_run "$CUSTOM_VIDEOSRC")"

# No sensor bound yet keeps the packaged camera.
videosrc_board 0x645d "Intel IPU7 CSI2 0" INTC1069
assert_eq "videosrc: no bound sensor unchanged" "$PACKAGED_VIDEOSRC" "$(videosrc_run)"

# Lunar Lake with the CVS bridge: rotation dropped, sensor kept.
videosrc_board 0x645d "ov08x40 0-0036" INTC10DE
assert_eq "videosrc: CVS Lunar Lake drops rotation" "${PACKAGED_VIDEOSRC/ ! videoflip method=rotate-180/}" "$(videosrc_run)"

# systemd metacharacters survive the EnvironmentFile round trip.
videosrc_board 0x645d "imx471 0-0010" INTC1069
QUOTED_VIDEOSRC='icamerasrc device-name=ov08x40-uf ! textoverlay text="a $b `c` \d"'
assert_eq "videosrc: quoting" "${QUOTED_VIDEOSRC/ov08x40-uf/imx471-uf}" "$(videosrc_run "$QUOTED_VIDEOSRC")"

echo "PASS: intel-ipu7-camera sleep hook, browser flag scriptlet, WirePlumber refresh, unit ordering, and relay pipeline tests"
