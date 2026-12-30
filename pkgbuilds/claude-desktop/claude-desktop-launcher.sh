#!/bin/bash
set -euo pipefail

user_flags=()
config_home="${XDG_CONFIG_HOME:-}"
[[ -n "$config_home" || -z "${HOME:-}" ]] || config_home="$HOME/.config"
flags_file="${config_home:+$config_home/claude-desktop-flags.conf}"

if [[ -n "$flags_file" && -f "$flags_file" && -r "$flags_file" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%%#*}"
    [[ -n "${line//[[:space:]]/}" ]] || continue
    read -r -a flags <<<"$line"
    user_flags+=("${flags[@]}")
  done <"$flags_file"
fi

# Chromium's own Ozone detection falls back to XWayland often enough to matter,
# and the result is a blurry window on every scaled display. Ask for Wayland
# directly, unless the user has already picked a platform themselves.
platform_flags=()
if [[ -n "${WAYLAND_DISPLAY:-}" || "${XDG_SESSION_TYPE:-}" == wayland ]]; then
  platform_flags=(--ozone-platform=wayland)

  for flag in "${user_flags[@]}" "$@"; do
    case "$flag" in
      --ozone-platform=* | --ozone-platform-hint=*) platform_flags=() ;;
    esac
  done
fi

# Electron picks its safeStorage backend from the desktop it detects. On
# Hyprland it detects neither GNOME nor KDE, so it falls back to basic_text,
# stores the OAuth tokens unencrypted, and reports that no system keyring is
# available even though one is running. Ask for the keyring where the
# detection has nothing to go on, and leave a desktop that has a backend of
# its own to keep it.
password_store_flags=()
case "${XDG_CURRENT_DESKTOP:-}" in
  *GNOME* | *KDE*) ;;
  *) password_store_flags=(--password-store=gnome-libsecret) ;;
esac

# Chromium only reads a switch's value after an equals sign, so a store given
# as two words is joined into one.
app_args=()
set -- "${user_flags[@]}" "$@"
while (($#)); do
  if [[ "$1" == --password-store && $# -gt 1 && "$2" != -* ]]; then
    app_args+=("$1=$2")
    password_store_flags=()
    shift 2
    continue
  fi
  case "$1" in
    --password-store | --password-store=*) password_store_flags=() ;;
  esac
  app_args+=("$1")
  shift
done

exec /usr/lib/claude-desktop/claude-desktop "${platform_flags[@]}" "${password_store_flags[@]}" "${app_args[@]}"
