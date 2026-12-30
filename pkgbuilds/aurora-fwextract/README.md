# aurora-fwextract

asahi-alarm's `asahi-fwextract` 0.9.2, built from the
asahi-alarm/asahi-alarm-installer `v0.9.2` tag instead of taken from the
asahi-alarm repository. The base recipe and install script come from
asahi-alarm/PKGBUILDs' `asahi-fwextract` 0.9.2-1, with the name, group, and
`arch` adjusted plus four backported patches from
`aurora-silicon/aurora-installer`:

- `0001-wifi-collect-the-BCM4388-rev-C2-firmware.patch` (`aurora-silicon/aurora-installer` `34f90a5`): keeps `C-4388__s-C2` BCM4388 rev C2 Wi-Fi firmware instead of dropping it on `asahi-fwupdate`.
- `0002-firmware-extract-H17-camera-tuning-from-current-daemon-locations.patch` (`aurora-silicon/aurora-installer` `a88e1d1`): extracts the H17 `1925` and IMX958 `2224` camera setfiles from root, `usr/sbin`, and `usr/libexec` camera daemons and adds `tests/test_isp.py`.
- `0003-firmware-isp-collect-camera-ANE-networks.patch` (`aurora-silicon/aurora-installer` `71205759c028`): collects `isp/afpp/<board>/ispane.afpp` as `apple/ispane-<board>.afpp` during local firmware rebuilds.
- `0004-asahi-firmware-ignore-macos-appledouble-sidecars.patch` (`aurora-silicon/aurora-installer` `98e0db58a8ed`): skips macOS AppleDouble (`._*`) and `.DS_Store` metadata entries during `all_firmware.tar.gz` extraction and in the Wi-Fi, Bluetooth, and ISP collectors, preventing `WiFiFWCollection.load()` from crashing on `._*` sidecars.

`.omarchy/package.json` watches upstream `asahi-alarm/asahi-alarm-installer`
`v` tags. On each sync bump, recheck all four carried patches against the new
upstream tag and drop any patch whose changes are already included upstream.

It ships `asahi-fwextract` and the `asahi_firmware` Python module that
`asahi-fwupdate` (from aurora-scripts) runs to rebuild the vendor firmware
archive. The install script runs `asahi-fwupdate` on install and upgrade, as
before. When it fails, as when the EFI system partition has no room for the new
copy, the script records it in `/var/lib/omarchy/mac-boot/firmware-pending`, and
omarchy-mac-boot's update verification finishes the firmware update once the
partition has room.

## Existing installations

`provides=("asahi-fwextract=$pkgver")` keeps old dependencies satisfied and
`replaces=('asahi-fwextract')` swaps the asahi-alarm package at the next
`pacman -Syu`. The runtime dependencies (`python`, `aurora-scripts`, `lzfse`)
are set in `package()`, because the build environment cannot install
aurora-scripts or lzfse.
