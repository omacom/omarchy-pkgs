#!/bin/bash
set -euo pipefail

user_flags=()
config_home="${XDG_CONFIG_HOME:-}"
[[ -n "$config_home" || -z "${HOME:-}" ]] || config_home="$HOME/.config"
flags_file="${config_home:+$config_home/codex-flags.conf}"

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

# Keep the official payload the default. Compact Mini is a version-specific
# workaround for native Wayland on Lua-backed Hyprland.
if [[ ${OMARCHY_CHATGPT_COMPACT_MINI:-} == "1" ]]; then
  compact=/usr/lib/chatgpt-compact-mini/ChatGPT
  if [[ -x $compact && ${platform_flags[0]:-} == "--ozone-platform=wayland" &&
    -n ${HYPRLAND_INSTANCE_SIGNATURE:-} ]] &&
    status=$(timeout 2s hyprctl status -j 2>/dev/null) &&
    [[ $status =~ \"configProvider\"[[:space:]]*:[[:space:]]*\"lua\" ]]; then
    export CODEX_PET_HYPRLAND_LUA_SUPPORTED=1
    exec "$compact" "${platform_flags[@]}" "${user_flags[@]}" "$@"
  fi
  printf '%s\n' 'Compact Mini is unavailable for this ChatGPT build or session; using the official payload.' >&2
fi

exec /usr/lib/chatgpt/ChatGPT "${platform_flags[@]}" "${user_flags[@]}" "$@"
