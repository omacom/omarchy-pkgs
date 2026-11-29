# fex-emu-rootfs-arch

Arch Linux x86/x86_64 EROFS root filesystem image (`/usr/share/fex-emu/RootFS/default.erofs`)
for `fex-emu` on Apple Silicon Macs.

Imported from `asahi-alarm/PKGBUILDs`, pinned to `asahi-alarm`'s `2026-10-12`
`rootfs/default.erofs.xz` release asset (`20261012-1`, strictly above
`asahi-alarm`'s `20260318-1`) so installed Macs upgrade cleanly in place as
`[asahi-alarm]` is retired, with the legacy `muvm` hard dependency removed so
`user4k`-native FEX setups do not pull in `muvm`, `libkrun`, or
`virglrenderer`.
