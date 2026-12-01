# Apple Silicon LTS kernel for Falcon

This optional kernel installs beside the normal Aurora kernel. Its kernel release is `6.18.66-dock-asahi-falcon-ARCH`. On Omarchy with Limine, select `linux-asahi-falcon-dock` for the test boot. Enrollment and management of the separately installed Falcon sensor are handled by the organization that supplies it.

## Source and maintenance

- Linux 6.18.66 comes from kernel.org and its release signature is checked with Greg Kroah-Hartman's vendored key.
- `asahi-6.18-base.patch.zst` carries the [Asahi 6.18.15 driver series](https://github.com/AsahiLinux/linux/tree/asahi-6.18.15-1) on 6.18.66, with the stable fixes and tracing entry points used by the test build.
- `aurora-usb4-import.patch.zst` imports the relevant Apple USB4, Type-C, PCIe, display and firmware support from the [pinned Aurora tree](https://github.com/omacom/linux-aurora/tree/4fdd0fc5c931ef9f14474942b37c3d451e97fc04). `aurora-usb4-compat.patch` shows the adaptations to the 6.18 interfaces. The J316c device tree is built from the same pin and checked against the known image.
- The smaller patches preserve the Apple DART firmware DMA windows, the GPU command-record format used by the installed Mesa, and battery status handling on the M1 Max.
- Version updates require a manual rebase and a new compatibility test for the sensor and hardware. Use `zstd -dc` to inspect the imported patch series.

## Tested hardware

The native test was on a 16-inch M1 Max MacBook Pro (J316c) with a CalDigit TS4. Disk unlock, Wi-Fi, the external display, dock keyboard and mouse, GPU compute and rendering, and Falcon 7.35 in full mode with a cloud connection passed together. Other models, a restart from this kernel, suspend/resume, and dock reconnection still need qualification.
