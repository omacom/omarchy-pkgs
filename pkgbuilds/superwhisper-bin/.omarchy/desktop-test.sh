#!/bin/bash
# Proves an update on an Omarchy desktop, as docs/upstream-sources.md describes. Hyprland starts Superwhisper's shortcut
# bridge and waits for it on every reload and at login, so a bridge that outlives its pipe freezes the desktop.

export XDG_RUNTIME_DIR=/run/user/$UID
for s in "$XDG_RUNTIME_DIR"/wayland-*; do [[ -S $s ]] && export WAYLAND_DISPLAY=${s##*/} && break; done
for d in "$XDG_RUNTIME_DIR"/hypr/*/; do [[ -S $d.socket.sock ]] && export HYPRLAND_INSTANCE_SIGNATURE=$(basename "$d"); done

if [[ ${1:-} == --setup ]]; then
  timeout 120 omarchy-install-dictation-superwhisper --background
  exit
fi

failed=0
ok() { echo "ok - $*"; }
fail() { echo "not ok - $*"; failed=1; }
ms() { echo $(( ($(date +%s%N) - $1) / 1000000 )); }
answers() { timeout 5 hyprctl version -j >/dev/null 2>&1; }
hyprland=$(pgrep -xo Hyprland)
bridges() { pgrep -P "$hyprland" -f 'superwhisper shortcut-bridge' | sort; }
gone() { for _ in {1..20}; do kill -0 "$1" 2>/dev/null || return 0; sleep 0.1; done; return 1; }

# A bridge left running holds Hyprland in pclose(); killing it lets the rest of the test run.
unfreeze() {
  echo "# Hyprland's main thread waits in $(cat /proc/"$hyprland"/wchan 2>/dev/null)"
  kill -KILL "$@" 2>/dev/null
  for _ in {1..10}; do answers && return; sleep 1; done
}

if ! answers; then
  fail "Hyprland answers after login"
  unfreeze $(pgrep -f 'superwhisper shortcut-bridge')
  exit 1
fi
ok "Hyprland answers after login"

live=$(bridges)
[[ $(wc -w <<<"$live") == 1 ]] && ok "one shortcut bridge runs as Hyprland's child" || fail "one shortcut bridge runs as Hyprland's child (found: ${live:-none})"

for i in 1 2 3; do
  old=$(bridges); start=$(date +%s%N)
  timeout 10 hyprctl reload >/dev/null 2>&1
  if ! answers; then
    fail "reload $i: Hyprland answers"; unfreeze $old; continue
  fi
  took=$(ms "$start")
  (( took < 2000 )) && ok "reload $i took ${took}ms" || fail "reload $i took ${took}ms"
  for pid in $old; do gone "$pid" || fail "reload $i: the old bridge $pid exits"; done
  [[ $(bridges | wc -l) == 1 ]] || fail "reload $i: one new bridge runs (found: $(bridges | xargs))"
done

command=$(sed -n "s/.*io\.popen(\"\(.*shortcut-bridge[^\"]*\)\".*/\1/p" ~/.config/superwhisper/shortcuts.lua | head -1)
if [[ -z $command ]]; then
  fail "found the bridge's command in ~/.config/superwhisper/shortcuts.lua"
else
  printf '%s\n' "$command" > "$XDG_RUNTIME_DIR/superwhisper-bridge-command"
  start_bridge() {
    local before=$(bridges)
    hyprctl eval "$1 = io.popen(io.open(os.getenv('XDG_RUNTIME_DIR') .. '/superwhisper-bridge-command'):read('l'), 'w')" >/dev/null
    sleep 2
    comm -13 <(echo "$before") <(bridges) | head -1
  }

  pid=$(start_bridge SUPERWHISPER_TEST_EOF)
  [[ -n $pid ]] || fail "a bridge started from shortcuts.lua's command runs as Hyprland's child"
  start=$(date +%s%N)
  timeout 10 hyprctl eval 'SUPERWHISPER_TEST_EOF:close()' >/dev/null 2>&1
  if [[ -n $pid ]] && answers && gone "$pid"; then
    took=$(ms "$start")
    (( took < 1000 )) && ok "a bridge exits ${took}ms after its pipe closes, with no bridge_close" || fail "a bridge exits ${took}ms after its pipe closes, with no bridge_close"
  else
    fail "a bridge exits when its pipe closes, with no bridge_close"; unfreeze "$pid"
  fi

  pid=$(start_bridge SUPERWHISPER_TEST_TERM)
  kill -TERM "$pid" 2>/dev/null
  if [[ -n $pid ]] && gone "$pid"; then ok "a bridge exits on SIGTERM"; else fail "a bridge exits on SIGTERM"; kill -KILL "$pid" 2>/dev/null; fi
  timeout 10 hyprctl eval 'SUPERWHISPER_TEST_TERM:close()' >/dev/null 2>&1
  answers || { fail "Hyprland answers after closing a terminated bridge's pipe"; unfreeze; }
fi

# Superwhisper's own shortcut goes through the bridge, so a recording that starts and cancels proves it still works.
phase() { superwhisper status 2>/dev/null | jq -r '.phase // empty'; }
sudo pacman -S --needed --noconfirm ydotool >/dev/null 2>&1
export YDOTOOL_SOCKET=$XDG_RUNTIME_DIR/ydotool.socket
(sudo setsid ydotoold --socket-path="$YDOTOOL_SOCKET" --socket-own="$(id -u):$(id -g)" >/dev/null 2>&1 &)
pactl load-module module-null-sink sink_name=desktop_test_sink >/dev/null
pactl load-module module-remap-source master=desktop_test_sink.monitor source_name=desktop_test_mic >/dev/null
pactl set-default-source desktop_test_mic
sleep 3
ydotool key 29:1 56:1 57:1 57:0 56:0 29:0 >/dev/null 2>&1; sleep 2
recording=$(phase)
ydotool key 1:1 1:0 >/dev/null 2>&1; sleep 2
after=$(phase)
echo "# phases: $recording -> $after"
[[ $recording == recording ]] && ok "Ctrl + Alt + Space starts a recording" || fail "Ctrl + Alt + Space starts a recording"
[[ -n $after && $after != recording ]] && ok "Escape ends it" || fail "Escape ends it"

exit $failed
