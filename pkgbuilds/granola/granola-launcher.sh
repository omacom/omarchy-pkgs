#!/bin/bash
set -euo pipefail

unset ELECTRON_RUN_AS_NODE

raw_user_flags=()
config_home="${XDG_CONFIG_HOME:-}"
[[ -n "$config_home" || -z "${HOME:-}" ]] || config_home="$HOME/.config"
flags_file="${config_home:+$config_home/granola-flags.conf}"

if [[ -n "$flags_file" && -f "$flags_file" && -r "$flags_file" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%%#*}"
    [[ -n "${line//[[:space:]]/}" ]] || continue
    read -r -a flags <<<"$line"
    raw_user_flags+=("${flags[@]}")
  done <"$flags_file"
fi

# Strip --start-hidden from config flags and CLI args, translating it to the
# env var checked by our packaged start-hidden patch.
user_flags=()
for flag in "${raw_user_flags[@]}"; do
  if [[ "$flag" == "--start-hidden" ]]; then
    export GRANOLA_START_HIDDEN=1
  else
    user_flags+=("$flag")
  fi
done

app_args=()
for arg in "$@"; do
  if [[ "$arg" == "--start-hidden" ]]; then
    export GRANOLA_START_HIDDEN=1
  else
    app_args+=("$arg")
  fi
done

# Chromium's own Ozone detection falls back to XWayland often enough to matter,
# and the result is a blurry window on every scaled display. Ask for Wayland
# directly, unless the user has already picked a platform themselves.
platform_flags=()
if [[ -n "${WAYLAND_DISPLAY:-}" || "${XDG_SESSION_TYPE:-}" == wayland ]]; then
  platform_flags=(--ozone-platform=wayland)

  for flag in "${user_flags[@]}" "${app_args[@]}"; do
    case "$flag" in
      --ozone-platform | --ozone-platform=* | --ozone-platform-hint | --ozone-platform-hint=*)
        platform_flags=()
        ;;
    esac
  done
fi

# Persist encrypted auth tokens via Secret Service on Hyprland/Wayland desktops
# unless the user explicitly selected another password store.
password_flags=(--password-store=gnome-libsecret)
for flag in "${user_flags[@]}" "${app_args[@]}"; do
  case "$flag" in
    --password-store | --password-store=*)
      password_flags=()
      ;;
  esac
done

# Suppress macOS/Squirrel update prompts; pacman manages upgrades.
if [[ -z "${GRANOLA_FEATURES:-}" ]]; then
  export GRANOLA_FEATURES='{"UPDATE_CHECKS":false}'
fi

# Chromium's PipeWire loopback capture can drop the default sink's .monitor
# source volume when recording system audio. Run a single flock-guarded watcher
# tied to Granola's PID to keep the monitor source at unity gain (65536).
if [[ "${GRANOLA_DISABLE_PIPEWIRE_GUARD:-0}" != "1" ]] &&
  command -v pactl >/dev/null 2>&1 &&
  command -v flock >/dev/null 2>&1; then
  parent_pid=$$
  lock_file="${XDG_RUNTIME_DIR:-/tmp}/granola-pw-monitor-${UID}.lock"
  (
    set +e
    exec 9>"$lock_file" 2>/dev/null || exit 0
    flock -n 9 || exit 0

    pactl_pid=""
    cleanup() {
      if [[ -n "$pactl_pid" ]]; then
        kill "$pactl_pid" 2>/dev/null || true
        wait "$pactl_pid" 2>/dev/null || true
        pactl_pid=""
      fi
    }
    trap cleanup EXIT INT TERM HUP

    while kill -0 "$parent_pid" 2>/dev/null; do
      exec 3< <(export LC_ALL=C; exec 9>&- pactl subscribe 2>/dev/null) || {
        sleep 2
        continue
      }
      pactl_pid=$!

      while kill -0 "$parent_pid" 2>/dev/null; do
        rc=0
        IFS= read -r -t 5 line <&3 || rc=$?
        if (( rc > 128 )); then
          continue
        elif (( rc != 0 )); then
          break
        fi
        case "$line" in
          "Event 'new' on source-output"* | "Event 'change' on source-output"*)
            sink=$(LC_ALL=C pactl get-default-sink 9>&- 2>/dev/null) || continue
            [[ -n "$sink" ]] || continue
            monitor="${sink}.monitor"
            vol=$(LC_ALL=C pactl get-source-volume "$monitor" 9>&- 2>/dev/null) || continue
            needs_restore=0
            rest="$vol"
            while [[ "$rest" =~ :[[:space:]]*([0-9]+)[[:space:]]*/ ]]; do
              if (( 10#${BASH_REMATCH[1]} < 65536 )); then
                needs_restore=1
                break
              fi
              rest="${rest#*"${BASH_REMATCH[0]}"}"
            done
            if (( needs_restore )); then
              LC_ALL=C pactl set-source-volume "$monitor" 65536 9>&- 2>/dev/null || true
            fi
            ;;
        esac
      done

      cleanup
      exec 3<&-
      kill -0 "$parent_pid" 2>/dev/null || break
      sleep 2
    done
  ) </dev/null >/dev/null 2>&1 &
fi

exec /usr/lib/granola/granola "${platform_flags[@]}" "${password_flags[@]}" "${user_flags[@]}" "${app_args[@]}"
