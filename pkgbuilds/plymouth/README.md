# plymouth (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/plymouth` (`26.134.222-3` -> `26.134.222-3.1`) carrying Aurora's display handover, nonblocking terminal input, splash keyboard lifetime, and evdev handover input-buffering fixes. `x86_64` remains on Arch's official `extra/plymouth`.

## Patches carried

1. Arch `26.134.222-3` cherry-pick (`cea90be39d263e388003a07d125b469c0803d55c`, Plymouth MR !388):
   - Prevents the default XKB keymap fallback from overriding `KEYMAP`.
2. `0001-ply-device-manager-Fix-race-in-fb_device_has_drm_dev.patch`:
   - Recognizes DRM-emulated framebuffers (`*drmfb`, such as `appledrmfb` / `simpledrmdrmfb`) via the `name` sysfs attribute without racing udev DRM enumeration during initramfs-to-root or `simpledrm`-to-`apple-drm` handover, while keeping udev parent lookup for both truncated 16-byte `fb_fix_screeninfo.id` names (e.g., `panel-mipi-dbid`) and fbdev fallback when `ply_renderer_open()` already failed for that exact sibling DRM card (including cards opened before udev initialized them). If a DRM card fails to open after `DeviceTimeout` (outside the timeout DRM scan), rescans `SUBSYSTEM_FRAME_BUFFER` so a previously skipped sibling `*drmfb` is retried immediately. Tracks `local_console_renderer` so retiring a console-owning fallback framebuffer renderer on DRM recovery transfers `local_console_terminal` even when another renderer is already open. Tested by `test-fb-drm-device.c` and `test.sh`.
3. `0001-ply-terminal-Keep-terminal-input-nonblocking.patch`:
   - Opens a separate `O_RDONLY | O_NONBLOCK | O_CLOEXEC` file description for terminal keyboard input while keeping the write descriptor blocking, uses `ply_terminal_get_input_fd()` for input reads in `ply-keyboard` and both the `drm` and `frame-buffer` renderers, and routes the renderer terminal callbacks through `ply_terminal_watch_for_input()` / `ply_terminal_stop_watching_for_input()` so terminal input survives hangup and delayed reopen without leaving a dangling `ply_fd_watch_t` pointer on `close_input_source()`. Tested by `test-terminal-input.c` and `test-renderer-terminal-input.c`.
4. `0001-Fix-splash-keyboard-lifetime.patch` (with `provides=('plymouth-script-keyboard-lifetime=1')`):
   - Notifies consumers before freeing renderer keyboards, updates the script plugin and `script-lib-plymouth` on keyboard attach/replace/detach, guards `GetCapslockState()` when no keyboard is attached, and preserves keyboard selection across splash hide/show instead of accessing freed memory during renderer removal (`simpledrm` -> `apple-drm`). Tested by `check-keyboard-lifetime.sh`, `test-keyboard-lifetime.c`, and `test-script-keyboard.c`.
5. `0002-ply-input-device-Buffer-input-during-renderer-handover.patch`:
   - Tracks active watchers on `ply_input_device_t` and queues unwatched UTF-8 evdev per-read chunks in a shared FIFO queue (capped at 4096 total bytes and wiped on flush/clear/free) while `ply-device-manager` has keyboards activated, replaying each evdev read as a discrete `ply_trigger_pull()` delivery in global arrival order once the replacement renderer attaches (`simpledrm` -> `apple-drm`, preserving separate `ESC`/`[`/`a` read boundaries and multi-keyboard order) and clearing/disabling buffering immediately on `ply_device_manager_deactivate_keyboards()`.
   - Strips the trailing NUL included by `xkb_keysym_to_utf8()` in `apply_compose_sequence_to_input_buffer()` so dead-key compose sequences do not truncate subsequent keystrokes.
   - Classifies Device Tree `simple-framebuffer` DRM devices as `PLY_RENDERER_TYPE_SIMPLEDRM` in `create_devices_for_udev_device()` (without changing `verify_drm_device()` policy) and defers `free_simpledrm_renderer()` until the replacement DRM renderer succeeds `ply_renderer_open()` so render-only cards with zero connectors (e.g., Apple GPU render nodes or `vgem`) do not tear down an active `simpledrm` splash, passing `local_console_terminal` to the replacement whenever the retired `simpledrm` or fallback fbdev renderer owns it. Tested by `test-input-handover.c` and `test-fb-drm-device.c`.

## Non-Apple aarch64 impact

- All four fixes are hardware-agnostic Plymouth handover and input-reliability fixes (fbdev/drm handover race, nonblocking TTY reads across keyboard and DRM/fbdev renderers, splash keyboard UAF fix, and evdev input preservation across renderer replacement) beneficial on all `aarch64` systems.
- Installed file layout, `backup=()`, `depends=()`, `optdepends=()`, and `plymouth.install` match Arch Linux ARM `extra/plymouth`.

## Retirement

Retire this shadow once upstream Plymouth and Arch Linux ARM's `extra/plymouth` carry all four fixes (fbdev/drm handover race, nonblocking terminal input, splash keyboard lifetime, and evdev handover buffering/DT simpledrm classification):

1. Verify `extra/plymouth` on `edge`, `rc`, and `stable` `aarch64` snapshots carries equivalent upstream fixes and strictly outranks the highest `plymouth` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`, accounting for any `sync-rebuilds` bumps).
2. Remove `pkgbuilds/plymouth`, its `docs/upstream-sources.md`, `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `plymouth` from the Omarchy `aarch64` channels.
