#!/bin/bash
# Launches Valve's native arm64 Steam client.
#
# Valve's own launcher (bin_steam.sh) only knows the x86 bootstrap, so this
# does its job for linuxarm64: unpack the client on first run, keep the
# ~/.steam links the client refuses to start without, and start the client
# again whenever it exits asking to be restarted after updating itself.

set -euo pipefail

bootstrap=/usr/lib/steam/bootstraplinux_linuxarm64.tar.xz
# The exit status Steam uses to ask to be started again.
restart_status=42

if [[ $(id -u) == 0 ]]; then
  echo "steam: cannot run as root" >&2
  exit 1
fi

# Like Valve's launcher, follow ~/.steam/steam when it points at a working
# install, so a library that was moved keeps working.
steamroot=$(readlink -e "$HOME/.steam/steam" || true)
if [[ -z $steamroot || ! -x $steamroot/steamrtarm64/steam ]]; then
  steamroot=${XDG_DATA_HOME:-$HOME/.local/share}/Steam
  if [[ ! -x $steamroot/steamrtarm64/steam ]]; then
    (umask 077 && mkdir -p "$steamroot" && tar -xJf "$bootstrap" -C "$steamroot")
  fi
fi

# The client sets Steam Play to the x86 Proton Experimental, which runs all of
# Wine under FEX, though Valve ships Proton Experimental (ARM64) beside it.
# Make that the default before the client first saves its settings. Steam keeps
# a config it finds, so a later choice in Settings > Compatibility stays.
config=$steamroot/config/config.vdf
if [[ ! -e $config ]]; then
  (
    umask 077
    mkdir -p "${config%/*}"
    cat >"$config" <<'VDF'
"InstallConfigStore"
{
  "Software"
  {
    "Valve"
    {
      "Steam"
      {
        "CompatToolMapping"
        {
          "0"
          {
            "name" "proton-experimental-arm64"
            "config" ""
            "priority" "75"
          }
        }
      }
    }
  }
}
VDF
  )
fi

mkdir -p "$HOME/.steam"
ln -sfn "$steamroot" "$HOME/.steam/steam"
ln -sfn "$steamroot" "$HOME/.steam/root"
# The arm64 counterpart of the sdk32/sdk64 links steam.sh makes for games
# that load the Steam API from ~/.steam.
ln -sfn "$steamroot/linuxarm64" "$HOME/.steam/sdkarm64"

# Valve's arm64 client is linked for 4K pages and a 16K-page kernel (Apple
# Silicon) cannot exec it. There, ask linux-aurora for 4K user pages, which
# the client's whole process tree inherits.
client=("$steamroot/steamrtarm64/steam")
pagesize=$(getconf PAGESIZE 2>/dev/null || true)
if [[ $pagesize =~ ^[0-9]+$ && $pagesize -ne 4096 ]]; then
  client=(/usr/lib/steam/steam-4k-pages "${client[@]}")
fi

# A game's x86 Linux build runs through Valve's FEX tool, which takes x86
# graphics drivers for the GPU from a guest graphics provider. Without one
# (NVIDIA N1x and GB10 have no x86 userspace driver) the game exits as it
# starts, so run such games through Proton instead. This is a workaround:
# drop it once those machines have an x86 graphics path.
x86_graphics() {
  local provider
  for provider in "${STEAM_COMPAT_GRAPHICS_PROVIDER:-}" \
    /usr/share/guestos/fex-mesa/graphics_provider.json \
    /usr/share/guestos/aurora-fex-mesa/graphics_provider.json; do
    if [[ -f $provider && -r $provider ]]; then
      return 0
    fi
  done
  return 1
}

# Steam reads config.vdf as it starts and writes it back when it exits, so
# only change it while no client is alive. The client and all it starts
# inherit this lock, which covers a client that is still starting; a second
# launch (steam://...) finds it held and hands its arguments to that client.
# The pid check covers a client started before this launcher took locks.
client_running() {
  local pid
  pid=$(cat "$HOME/.steam/steam.pid" 2>/dev/null) || return 1
  [[ $pid =~ ^[0-9]+$ && $(cat "/proc/$pid/comm" 2>/dev/null) == "steam" ]]
}

cd "$steamroot"
exec 9>"$steamroot/.launcher.lock"
while :; do
  if ! x86_graphics && flock -n 9 && ! client_running; then
    /usr/lib/steam/steam-proton-native-games "$steamroot" || true
  fi

  status=0
  "${client[@]}" "$@" || status=$?
  ((status == restart_status)) || exit "$status"
done
