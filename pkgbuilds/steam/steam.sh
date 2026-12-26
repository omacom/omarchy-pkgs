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
# Proton and x86 games load steamclient.so through sdk32 and sdk64 even on ARM.
for arch in 32 64 arm64; do
  sdk=$HOME/.steam/sdk$arch
  if [[ ! -e $sdk || -L $sdk ]]; then
    ln -sfn "$steamroot/linux$arch" "$sdk"
  fi
done

# Valve's arm64 client is linked for 4K pages and a 16K-page kernel (Apple
# Silicon) cannot exec it. There, ask linux-aurora for 4K user pages, which
# the client's whole process tree inherits.
client=("$steamroot/steamrtarm64/steam")
pagesize=$(getconf PAGESIZE 2>/dev/null || true)
if [[ $pagesize =~ ^[0-9]+$ && $pagesize -ne 4096 ]]; then
  client=(/usr/lib/steam/steam-4k-pages "${client[@]}")
fi

cd "$steamroot"
while :; do
  status=0
  "${client[@]}" "$@" || status=$?
  ((status == restart_status)) || exit "$status"
done
