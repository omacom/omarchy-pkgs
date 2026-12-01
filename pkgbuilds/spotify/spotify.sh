#!/bin/bash

# Substitute XDG_CONFIG_HOME by ~/.config if the env var is unset or empty
XDG_CONFIG_HOME=${XDG_CONFIG_HOME:-~/.config}

# Allow users to override command-line options
if [[ -f "${XDG_CONFIG_HOME}/spotify-flags.conf" ]]; then
    mapfile -t SPOTIFY_USER_FLAGS <<< "$(grep -v '^#' "${XDG_CONFIG_HOME}/spotify-flags.conf")"
    echo "User flags:" "${SPOTIFY_USER_FLAGS[@]}"
fi

# Spotify runs on XWayland unless the last --ozone-platform says otherwise. There,
# decoding video in hardware crashes its GPU process: ANGLE opens the X11 display
# as a Wayland one. Decode in software until Chromium names the platform.
# https://issues.chromium.org/issues/567222741
platform=x11
for flag in "${SPOTIFY_USER_FLAGS[@]}" "$@"; do
    if [[ $flag == -?(-)ozone-platform=* ]]; then
        platform=${flag#*=}
    fi
done

XWAYLAND_FLAGS=()
if [[ $platform == "x11" ]]; then
    XWAYLAND_FLAGS=(--disable-accelerated-video-decode)
fi

# Launch Spotify with the given flags
exec /opt/spotify/spotify "${XWAYLAND_FLAGS[@]}" "${SPOTIFY_USER_FLAGS[@]}" "$@"
