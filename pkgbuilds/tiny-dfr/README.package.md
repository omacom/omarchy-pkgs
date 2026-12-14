# tiny-dfr

Asahi Linux's minimal Touch Bar (Dynamic Function Row) daemon for Apple Silicon
MacBook Pro models with a Touch Bar (`apple,j293` 13-inch M1 and `apple,j493`
13-inch M2).

Built from the `AsahiLinux/tiny-dfr` release tag with no source patches. The
package ships upstream's udev rules (`99-touchbar-seat.rules` and
`99-touchbar-tiny-dfr.rules`) and `tiny-dfr.service`: udev moves the Touch Bar
DRM (`adp`) and touchscreen (`apple_z2`) devices off `seat0` onto
`seat-touchbar` and starts `tiny-dfr.service` only when a Touch Bar input
device is present, so non-Touch-Bar Macs are unaffected.

`systemd-backlight@` is masked for both `228200000.display-pipe.0` and
`228600000.dsi.0` (`panel-summit` on `linux-aurora`) so saved backlight state
does not conflict with `tiny-dfr`'s adaptive brightness management, and a
systemd drop-in (`10-backlight-rw.conf`) grants `ReadWritePaths=` for those
Touch Bar `brightness` attributes under `ProtectKernelTunables=true`.

Packaged for `aarch64` only; x86_64 T2 Macs use the kernel's built-in Touch Bar
driver (`migrations/1785944594.sh` in `omacom/omarchy` removes `tiny-dfr` on T2).

On a running Touch Bar Mac, reboot after a fresh install so
`99-touchbar-seat.rules` isolates the Touch Bar DRM device before the
compositor opens it and udev starts `tiny-dfr.service`.
