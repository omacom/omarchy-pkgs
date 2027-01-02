# plymouth (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/plymouth` (`26.134.222-3` -> `26.134.222-3.1`) carrying Aurora's display handover, nonblocking terminal input, coldplug-free startup, splash keyboard lifetime, inherited HDR->SDR connector reset, and damage-only DRM flush fixes. `x86_64` remains on Arch's official `extra/plymouth`.

## Patches carried

1. Arch `26.134.222-3` cherry-pick (`cea90be39d263e388003a07d125b469c0803d55c`, Plymouth MR !388):
   - Prevents the default XKB keymap fallback from overriding `KEYMAP`.
2. `0001-ply-device-manager-Fix-race-in-fb_device_has_drm_dev.patch`:
   - Recognizes DRM-emulated framebuffers (`*drmfb`, such as `appledrmfb` / `simpledrmdrmfb`) via the `name` sysfs attribute without racing udev DRM enumeration during initramfs-to-root or `simpledrm`-to-`apple-drm` handover, while keeping the udev parent/`ID_PATH` lookup as a fallback for DRM fbdev drivers whose 16-byte `fb_fix_screeninfo.id` truncates the `drmfb` suffix (e.g., `panel-mipi-dbid`). Tested by `test-fb-drm-device.c`.
3. `0001-ply-terminal-Keep-terminal-input-nonblocking.patch`:
   - Opens a separate `O_RDONLY | O_NONBLOCK | O_CLOEXEC` file description for terminal keyboard input while keeping the write descriptor blocking, preventing a stale readiness wakeup from stalling `plymouthd` and LUKS unlock replies. Tested by `test-terminal-input.c`.
4. `0001-systemd-units-Start-plymouthd-without-waiting-for-coldplug.patch`:
   - Orders `plymouth-start.service` after `systemd-udevd.service` (and `dracut-pre-trigger.service`) instead of waiting for full `systemd-udev-trigger.service` coldplug to finish, trimming ~0.7 s off Apple Silicon splash startup.
5. `0001-Fix-splash-keyboard-lifetime.patch` (with `provides=('plymouth-script-keyboard-lifetime=1')`):
   - Notifies consumers before freeing renderer keyboards, updates the script plugin and `script-lib-plymouth` on keyboard attach/replace/detach, guards `GetCapslockState()` when no keyboard is attached, and preserves keyboard selection across splash hide/show instead of accessing freed memory during renderer removal (`simpledrm` -> `apple-drm`). Tested by `check-keyboard-lifetime.sh`, `test-keyboard-lifetime.c`, and `test-script-keyboard.c`.
6. `0002-drm-Reset-inherited-HDR-connector-state-before-SDR.patch`:
   - Atomically clears inherited `HDR_OUTPUT_METADATA` and `Colorspace` connector properties before scanning out an SDR boot/shutdown splash, retrying on failure and preserving legacy KMS paths where atomic is unsupported. Tested by `test-drm-sdr.c`.
7. `0003-drm-Flush-only-the-damaged-areas.patch`:
   - Passes only the copied damage rectangles (up to 16 clips, merged into a bounding box past 16) to `drmModeDirtyFB()` instead of flushing the entire framebuffer on every animation frame, avoiding full-screen shadow-plane copies (e.g., 14.5 MB per frame on a 2408x1506 `simpledrm` boot framebuffer) while still flushing the whole buffer after a scan-out reset. If `drmModeDirtyFB()` fails with an error other than `-ENOSYS` (such as `-ENOMEM` on a shadow-plane atomic update), preserves `updated_region` and pending whole-buffer flush state so the missed areas are retried on the next redraw. Tested by `test-drm-damage.c`.

## Non-Apple aarch64 impact

- All six fixes are hardware-agnostic Plymouth improvements (fbdev/drm handover race, nonblocking TTY reads, coldplug startup ordering, keyboard UAF fix, HDR->SDR connector reset, and partial `drmModeDirtyFB` damage flushes) beneficial on all `aarch64` systems.
- Installed file layout, `backup=()`, `depends=()`, `optdepends=()`, and `plymouth.install` match Arch Linux ARM `extra/plymouth`.

## Retirement

Retire this shadow once upstream Plymouth and Arch Linux ARM's `extra/plymouth` carry all six fixes:

1. Verify `extra/plymouth` on `edge`, `rc`, and `stable` `aarch64` snapshots carries equivalent upstream fixes and strictly outranks the highest `plymouth` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`, accounting for any `sync-rebuilds` bumps).
2. Remove `pkgbuilds/plymouth`, its `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `plymouth` from the Omarchy `aarch64` channels.
