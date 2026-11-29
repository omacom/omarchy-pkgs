# fex-emu-rootfs-arch

Arch Linux x86/x86_64 EROFS root filesystem image (`/usr/share/fex-emu/RootFS/default.erofs`)
for `fex-emu` on Apple Silicon Macs.

Imported from `asahi-alarm/PKGBUILDs` (`20260318-1`) at `pkgrel=2` so installed
Macs upgrade cleanly in place as `[asahi-alarm]` is retired, with the legacy
`muvm` hard dependency removed so `user4k`-native FEX setups do not pull in
`muvm`, `libkrun`, or `virglrenderer`.
