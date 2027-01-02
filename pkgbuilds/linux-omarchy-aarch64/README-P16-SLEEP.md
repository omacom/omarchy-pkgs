# ProArt P16 coordinated suspend-to-idle

The ASUS ProArt P16 needs coordinated CPU and power-domain idle as well as late ACPI LPS0 entry/early exit to stay asleep and wake on lid open. The patch set matches ASUS ProArt P16 systems with the NVIDIA `NVDA6210` ACPI device; it does not depend on ASUS WMI. It requires the firmware OSLPI acknowledgement, cached PSCI OSI capability and full coverage of 18 or 20 present CPUs with the expected four-level hierarchy, three parent levels and seven combinations. Known H7607BA BIOS 303 and 305 descriptors are accepted; incompatible descriptors fall back. The 18-CPU SKU has not been tested on hardware.

Boot the kernel normally with `s2idle`. `acpi.n1x_coordinated_s2idle=0` disables the new path for comparison; `=1` cannot force admission on incompatible hardware.

## Patch order

| Patch | Purpose |
| --- | --- |
| 3160 (was 1120) | Defer hotplug work across system resume, from [Cole Leavitt's PCI series](https://patchwork.ozlabs.org/project/linux-pci/patch/20261018163910.132231-1-cole@unwrap.rs/). |
| 3161 (1121) | Retry the soldered P16 SD reader's PCI identity for a bounded time on resume. |
| 3162 (1122) | Port NVIDIA's coordinated hierarchy ([586](https://github.com/NVIDIA/NV-Kernels/pull/586), [599](https://github.com/NVIDIA/NV-Kernels/pull/599), [601](https://github.com/NVIDIA/NV-Kernels/pull/601)) with suspend-only admission and fallback. |
| 3163 (1123) | Move the MT8901 LPS0 notifications into late suspend and early resume only on the admitted P16, avoiding the early EC wake. |
| 3164 (1124) | Admit compatible P16 firmware automatically, with a disable override. |
| 3165-3167 (1125-1127) | Retain and saturate the stock DRIPS fallback latency adjustment and admit the complete known BIOS 305 profiles. |
| 3168 | Retain the direct idle rules, keep working CPUs' idle drivers if another CPU lacks usable `_LPI`, and abort a coordinated suspend if the hierarchy needs rebuilding during LPS0 preparation. |

Apply the series after existing `2873`. DT `system-state` excludes a state from runtime selection but permits system sleep; the separate `disable` mask also excludes it from system sleep. The existing N1x/PSCI groundwork (including `1023`) and MT8901 LPS0 support remain in place. The existing `1119` NVMe simple-suspend quirk is required for sustained low-power sleep on 7.3.6 and later, not for lid wake itself. No additional NVMe quirk, peripheral USB wake patch, other platform driver or NVIDIA driver change is included here.

## Physical evidence and remaining validation

- H7607BA BIOS 303, 20 CPUs, on the older five-patch candidate: three manual lid cycles, about 2.5 to 20 minutes, with GPU, Wi-Fi and SD back after resume. One was confirmed as lid-only wake. One measured 0.449 Wh in 1225.775 s (1.319 W, including transitions).
- [Independent BIOS 303 comparison](https://github.com/omacom/omarchy-pkgs/pull/1958#issuecomment-6715195039): older 1120-1125 set without the other platform patches. Stock/control self-woke in about 4-6 s; the patched system slept 12 min to 3 h 17 min. Two intervals measured 1.546 and 1.559 W. RTC alarms did not wake the patched system in that test; the early stock wake prevented a comparison.
- [Independent BIOS 305 report](https://github.com/omacom/omarchy-pkgs/pull/1958#issuecomment-7308953516): 7.3.6-20 with the earlier sleep series plus the USB wake patch. The lid woke the system (IRQ 72); sustained sleep required full NVMe shutdown. With an NVMe quirk on both drives, the report measured 1.67 W across 34 minutes of lid-closed sleep. Current master has the DMI-based NVMe quirk already.

These intervals do not measure physical DRIPS residency or validate the current package. On the rebuilt kernel, retest on battery with the normal kernel kept as a fallback: confirm coordinated admission and `s2idle`, then repeat lid-only wake and an overnight cycle. Capture timestamps, `suspend_stats`, wake IRQ and kernel log, `BAT0/energy_now` before/after, and GPU, Wi-Fi and SD reader recovery. Record model/CPU count, BIOS and kernel version. RTC and peripheral wake are not promised by this patch set.
