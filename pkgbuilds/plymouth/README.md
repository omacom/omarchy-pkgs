# plymouth (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/plymouth` (`26.134.222-3` -> `26.134.222-3.1`) carrying Aurora's display handover, nonblocking terminal input, splash keyboard lifetime, and evdev handover input-buffering fixes. `x86_64` remains on Arch's official `extra/plymouth`.

## Patches carried

1. Arch `26.134.222-3` cherry-pick (`cea90be39d263e388003a07d125b469c0803d55c`, Plymouth MR !388):
   - Prevents the default XKB keymap fallback from overriding `KEYMAP`.
2. `0001-ply-device-manager-Fix-race-in-fb_device_has_drm_dev.patch`:
   - Recognizes DRM-emulated framebuffers (`*drmfb`, such as `appledrmfb` / `simpledrmdrmfb`) via the `name` sysfs attribute without racing udev DRM enumeration during initramfs-to-root or `simpledrm`-to-`apple-drm` handover, while keeping the udev parent/`ID_PATH` lookup for both truncated 16-byte `fb_fix_screeninfo.id` names (e.g., `panel-mipi-dbid`) and `/dev/fb0` fallback when `ply_renderer_open()` already failed for that exact sibling DRM card. Tested by `test-fb-drm-device.c` and `test.sh`.
3. `0001-ply-terminal-Keep-terminal-input-nonblocking.patch`:
   - Opens a separate `O_RDONLY | O_NONBLOCK | O_CLOEXEC` file description for terminal keyboard input while keeping the write descriptor blocking, uses `ply_terminal_get_input_fd()` for input reads in `ply-keyboard` and both the `drm` and `frame-buffer` renderers, and routes the renderer terminal callbacks through `ply_terminal_watch_for_input()` / `ply_terminal_stop_watching_for_input()` so terminal input survives hangup and delayed reopen without leaving a dangling `ply_fd_watch_t` pointer on `close_input_source()`. Tested by `test-terminal-input.c` and `test-renderer-terminal-input.c`.
4. `0001-Fix-splash-keyboard-lifetime.patch` (with `provides=('plymouth-script-keyboard-lifetime=1')`):
   - Notifies consumers before freeing renderer keyboards, updates the script plugin and `script-lib-plymouth` on keyboard attach/replace/detach, guards `GetCapslockState()` when no keyboard is attached, and preserves keyboard selection across splash hide/show instead of accessing freed memory during renderer removal (`simpledrm` -> `apple-drm`). Tested by `check-keyboard-lifetime.sh`, `test-keyboard-lifetime.c`, and `test-script-keyboard.c`.
5. `0002-ply-input-device-Buffer-input-during-renderer-handover.patch`:
   - Tracks active watchers on `ply_input_device_t` and buffers unwatched UTF-8 evdev keystrokes (bounded to 4096 bytes and wiped on clear/free) while `ply-device-manager` has keyboards activated, flushing them in strict FIFO order once the replacement renderer attaches (`simpledrm` -> `apple-drm`) and clearing/disabling buffering immediately on `ply_device_manager_deactivate_keyboards()`.
   - Also classifies Device Tree `simple-framebuffer` DRM devices as `PLY_RENDERER_TYPE_SIMPLEDRM` in `create_devices_for_udev_device()` (without changing `verify_drm_device()` policy) so `free_simpledrm_renderer()` cleanly replaces DT `simpledrm` even when native DRM `add` arrives before `simpledrm` `remove`. Tested by `test-input-handover.c` and `test-fb-drm-device.c`.

## Non-Apple aarch64 impact

- All four fixes are hardware-agnostic Plymouth handover and input-reliability fixes (fbdev/drm handover race, nonblocking TTY reads across keyboard and DRM/fbdev renderers, splash keyboard UAF fix, and evdev input preservation across renderer replacement) beneficial on all `aarch64` systems.
- Installed file layout, `backup=()`, `depends=()`, `optdepends=()`, and `plymouth.install` match Arch Linux ARM `extra/plymouth`.

## Retirement

Retire this shadow once upstream Plymouth and Arch Linux ARM's `extra/plymouth` carry all four fixes (fbdev/drm handover race, nonblocking terminal input, splash keyboard lifetime, and evdev handover buffering/DT simpledrm classification):

1. Verify `extra/plymouth` on `edge`, `rc`, and `stable` `aarch64` snapshots carries equivalent upstream fixes and strictly outranks the highest `plymouth` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`, accounting for any `sync-rebuilds` bumps).
2. Remove `pkgbuilds/plymouth`, its `docs/upstream-sources.md`, `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `plymouth` from the Omarchy `aarch64` channels.
