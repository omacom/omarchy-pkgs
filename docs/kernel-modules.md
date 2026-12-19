# Out-of-tree kernel modules

This document sets the policy for signing out-of-tree kernel modules in `omarchy-pkgs` under UEFI Secure Boot.

## Upstream first

Hardware support belongs in upstream Linux and `linux-firmware`. `linux-omarchy` tracks recent mainline kernels closely, so upstream drivers reach users automatically with no ongoing maintenance cost.

When a fix or board quirk is already posted upstream, prefer a tightly scoped in-tree kernel patch over a forked out-of-tree module. Keep `linux-omarchy`, `linux-omarchy-eevdf`, and `linux-omarchy-muqss` in parity for x86_64 changes unless a module is architecture-specific.

## Why Omarchy does not sign every DKMS driver

Under UEFI Secure Boot, `linux-omarchy` enforces `integrity` kernel lockdown (`CONFIG_LOCK_DOWN_IN_EFI_SECURE_BOOT=y`) and accepts only modules signed with the kernel build key. Both `shim` signing review and Easy Anti-Cheat Linux v2 require this enforcement.

Every centrally signed module runs in Ring 0 under lockdown and shares Omarchy's trust chain. Each out-of-tree driver also adds ongoing build, compatibility, and security maintenance across every kernel update and variant.

## Admission criteria

Open an issue and get maintainer approval before opening a PR that adds a new signed out-of-tree module. A candidate must meet all three criteria:

1. **Essential hardware enablement, not tuning.** Without the module, a primary device fails to work (GPU, display output, camera, network, audio, or input). Fan-curve overrides, undervolting, RGB control, and extra sensor telemetry do not qualify when hardware already runs safely on BIOS defaults.
2. **Broad demand or target hardware need, with no timely upstream path.** The module serves a large share of Secure Boot users or certified target hardware. No mainline kernel or `linux-firmware` fix is landing soon.
3. **Clean Ring 0 security and named maintenance.** The driver is vendor-backed or actively maintained upstream under a compatible license, with a maintainer committed to keeping it building across kernel updates. Drivers that expose raw hardware-poking interfaces or bypass ACPI resource conflicts do not qualify.

Modules that fail these criteria will not be signed centrally, even when a PR builds cleanly.

## Currently signed out-of-tree modules

| Module | Architectures | Reason |
|---|---|---|
| `nvidia-open` | `x86_64`, `aarch64` | Primary GPU driver for Turing and newer NVIDIA GPUs |
| `nvidia-580xx` | `x86_64` | Primary GPU driver for Maxwell, Pascal, and Volta NVIDIA GPUs |
| `ipu7` | `x86_64` | Laptop camera enablement on Intel Panther Lake systems |
| `v4l2loopback` | `x86_64`, `aarch64` | Virtual camera device required by `ipu7` camera relay and video apps |
| `openrazer` | `x86_64` | Primary input and hardware support for Razer laptops and peripherals |
| `xpadneo` | `x86_64`, `aarch64` | Bluetooth Xbox controller driver |

These modules currently build as split packages inside the `linux-omarchy*` recipes. Once Omarchy's dedicated module signing key lands, they move to standalone packages outside the kernel recipes while keeping the same admission bar.

## Options for unsigned DKMS modules

If you rely on a DKMS module that Omarchy does not sign (such as `it87`, `nct6687d`, `asrock-nct6683`, `ryzen_smu`, `virtualbox`, or `zfs`), use one of these options:

1. **Disable Secure Boot when you do not need it.** `linux-omarchy` enters lockdown only when UEFI Secure Boot is active. With Secure Boot off, DKMS modules build and load normally.
2. **Dual-boot stock Arch `linux` alongside `linux-omarchy`.** Stock Arch `linux` does not force lockdown on Secure Boot. Enroll your own `sbctl` key in UEFI `db` (never as a MOK) to sign stock `linux` for DKMS or hibernation sessions, and boot `linux-omarchy` for Easy Anti-Cheat sessions.
3. **Local Machine Owner Keys (planned with `shim`).** Once Omarchy's Microsoft-signed `shim` ships, `linux-omarchy` will enable `CONFIG_INTEGRITY_MACHINE_KEYRING=y`. Default installs keep the `.machine` keyring empty so Easy Anti-Cheat keeps working. Users who accept trading off Easy Anti-Cheat can then enroll a local DKMS MOK through `mokutil` and `MokManager`.

`linux-omarchy` does not verify kernel modules against the `.platform` keyring (UEFI `db`). Enrolling custom keys in UEFI `db` lets you boot alternate kernels without weakening module verification on the locked-down kernel.
