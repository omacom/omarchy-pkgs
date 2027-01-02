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

# Chromium's PipeWire loopback capture can drop a sink's .monitor source volume
# when Granola records system audio. Run a single flock-guarded watcher tied to
# Granola's PID, restoring a .monitor source to unity gain (65536) only when
# the source-output event belongs to Granola's own process tree.
if [[ "${GRANOLA_DISABLE_PIPEWIRE_GUARD:-0}" != "1" ]] &&
  command -v pactl >/dev/null 2>&1 &&
  command -v flock >/dev/null 2>&1; then
  parent_pid=$$
  lock_file="${XDG_RUNTIME_DIR:-/tmp}/granola-pw-monitor-${UID}.lock"
  # Double-fork so the watcher is reparented to the session reaper rather than
  # leaving a zombie child under Electron if it exits early.
  (
    (
      set +e
      exec 9>"$lock_file" 2>/dev/null || exit 0

      # On quick restart, the previous instance's watcher can hold the lock for
      # up to one read timeout (~2s) while shutting down. Retry briefly while
      # our Granola process is alive, then bow out if another live instance owns
      # the lock.
      acquired=0
      for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do
        kill -0 "$parent_pid" 2>/dev/null || exit 0
        if flock -n 9; then
          acquired=1
          break
        fi
        sleep 0.5
      done
      (( acquired )) || exit 0

    is_granola_pid() {
      local pid="$1" depth=0 stat ppid
      [[ "$pid" =~ ^[0-9]+$ ]] || return 1
      while (( depth < 16 )); do
        [[ "$pid" == "$parent_pid" ]] && return 0
        (( pid <= 1 )) && return 1
        { IFS= read -r stat <"/proc/$pid/stat"; } 2>/dev/null || return 1
        stat="${stat##*) }"
        read -r _ ppid _ <<<"$stat"
        [[ "$ppid" =~ ^[0-9]+$ ]] || return 1
        pid="$ppid"
        depth=$((depth + 1))
      done
      return 1
    }

    find_granola_monitor_source() {
      local target_id="$1"
      local in_block=0 so_source="" so_pid="" line src_id src_name
      while IFS= read -r line; do
        if [[ "$line" == "Source Output #"* ]]; then
          if (( in_block )); then
            break
          fi
          if [[ "$line" == "Source Output #${target_id}" ]]; then
            in_block=1
          fi
        elif (( in_block )); then
          if [[ "$line" =~ ^[[:space:]]*Source:[[:space:]]*([0-9]+)[[:space:]]*$ ]]; then
            so_source="${BASH_REMATCH[1]}"
          elif [[ "$line" =~ ^[[:space:]]*application\.process\.id[[:space:]]*=[[:space:]]*\"([0-9]+)\"[[:space:]]*$ ]]; then
            so_pid="${BASH_REMATCH[1]}"
          fi
        fi
      done < <(LC_ALL=C pactl list source-outputs 9>&- 2>/dev/null)

      [[ -n "$so_source" && -n "$so_pid" ]] || return 1
      is_granola_pid "$so_pid" || return 1

      while IFS=$'\t' read -r src_id src_name _; do
        if [[ "$src_id" == "$so_source" && "$src_name" == *.monitor ]]; then
          printf '%s\n' "$src_name"
          return 0
        fi
      done < <(LC_ALL=C pactl list short sources 9>&- 2>/dev/null)
      return 1
    }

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
        IFS= read -r -t 2 line <&3 || rc=$?
        if (( rc > 128 )); then
          continue
        elif (( rc != 0 )); then
          break
        fi
        case "$line" in
          "Event 'new' on source-output #"* | "Event 'change' on source-output #"*)
            so_id="${line##*#}"
            so_id="${so_id%"${so_id##*[![:space:]]}"}"
            [[ "$so_id" =~ ^[0-9]+$ ]] || continue
            monitor=$(find_granola_monitor_source "$so_id") || continue
            [[ -n "$monitor" ]] || continue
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
  )
fi

exec /usr/lib/granola/granola "${platform_flags[@]}" "${password_flags[@]}" "${user_flags[@]}" "${app_args[@]}"
