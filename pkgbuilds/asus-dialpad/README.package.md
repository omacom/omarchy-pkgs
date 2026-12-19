# asus-dialpad

Linux hardware daemon and unprivileged Hyprland/Omarchy session controller for ASUS touchpad-integrated DialPads (including ASUS ProArt PX13 `ASCP1A03` / `093A:3034` and other supported ASUS DialPad touchpads).

## Architecture

- **`asus-dialpad-daemon`** (hardened system service):
  - Exclusively grabs the touchpad `evdev` and forwards non-dial touches through a cloned `uinput` virtual touchpad (`ASUS DialPad Virtual Touchpad`), preserving multi-finger gestures, palm rejection, and disable-while-typing.
  - Detects the top-right corner inward swipe (or top-right long press) to toggle DialPad mode and controls the illuminated ring LED via HID Feature Report `0x0D` (`HIDIOCSFEATURE`) over `/dev/hidraw*`.
  - Runs polar rotation and center tap/click/long-press detection in mixed mode and emits JSON-line events over `/run/asus-dialpad/events.sock`.
  - Never accesses `/home`, never parses user-writable config files, and never executes commands.
- **`asus-dialpad-session`** (unprivileged systemd user service):
  - Listens to `/run/asus-dialpad/events.sock` and Hyprland's `.socket2.sock` for per-app profiles.
  - Dispatches Omarchy controls (`omarchy-audio-output-volume`, `omarchy-brightness-display`, Hyprland workspace/zoom, `wtype` shortcuts, and daemon scroll wheel) and updates the `omarchy.dialpad` Quickshell overlay (or `omarchy-osd` fallback).

## User Configuration

Optional user overrides live at `~/.config/asus-dialpad/config.json`:

```json
{
  "default_profile": ["volume", "brightness", "scroll", "workspaces", "zoom"],
  "app_profiles": {
    "krita": ["brush", "undo", "zoom", "volume"]
  }
}
```
