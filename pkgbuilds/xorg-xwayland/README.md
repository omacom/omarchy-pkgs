# xorg-xwayland (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/xorg-xwayland` (`26.1.0-1` -> `26.1.0-1.1`) carrying Aurora's resize pixmap direct-scanout fix. `x86_64` remains on Arch's official `extra/xorg-xwayland`.

## Patch carried

1. `0001-xwayland-Replace-the-window-pixmap-composite-allocates-on-resize.patch`:
   - When an X11 window is resized, Composite allocates the new backing pixmap via `screen->CreatePixmap`, which does not consult the window's per-surface `zwp_linux_dmabuf_feedback_v1` scanout tranche. Without reallocating that pixmap before its first commit, `xwl_window_swap_pixmap()` turns it into a persistent window buffer, causing the Wayland compositor to drop out of direct scanout back to GPU composition on every Nth frame of fullscreen X11 applications and games.
   - Marks `xwl_window->window_pixmap_needs_realloc = TRUE` in `xwl_window_set_window_pixmap()` when dimensions change, clears it only after `xwl_window_realloc_pixmap()` replaces the pixmap (or when swapping in an existing scanout buffer or client pixmap), and reallocates non-client server pixmaps on the first `xwl_window_swap_pixmap()` before committing. If reallocation fails transiently, the resize pixmap is presented once and its `xwl_window_buffer` is marked `discard` so compositor release disposes it instead of adding it to `window_buffers_available`.

## Packaging notes

- Retains upstream GPG tarball signature verification (`validpgpkeys` vendored at `keys/pgp/67DC86F2623FC5FD4BB5225D14706DBE1E4B4540.asc`).
- Preserves Arch Linux ARM `extra/xorg-xwayland` installed files, `depends=()`, `provides=('xorg-server-xwayland')`, and `conflicts=('xorg-server-xwayland')`. `replaces=('xorg-server-xwayland')` is omitted because `xorg-server-xwayland` was retired upstream in 2021 and `replaces=` is restricted in `release/owners.json`.

## Non-Apple aarch64 impact

- Benefits any `aarch64` Wayland compositor using `linux-dmabuf-v1` v4 scanout tranches (Apple Silicon, Qualcomm Adreno, Panfrost/Mali, Freedreno) by preventing non-scanout resize pixmaps from remaining in the window buffer rotation.

## Retirement

Retire this shadow once upstream Xwayland and Arch Linux ARM's `extra/xorg-xwayland` carry the fix:

1. Verify `extra/xorg-xwayland` on `edge`, `rc`, and `stable` `aarch64` snapshots carries the upstream fix and strictly outranks the highest `xorg-xwayland` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`, accounting for any `sync-rebuilds` bumps).
2. Remove `pkgbuilds/xorg-xwayland`, its `docs/upstream-sources.md`, `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `xorg-xwayland` from the Omarchy `aarch64` channels.
