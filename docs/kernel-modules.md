# Out-of-tree kernel modules

This document sets the policy for signing out-of-tree kernel modules in `omarchy-pkgs` under UEFI Secure Boot.

## Upstream first

Hardware support belongs in upstream Linux and `linux-firmware`. `linux-omarchy` tracks recent mainline kernels closely, so upstream drivers reach users automatically with no ongoing maintenance cost.

When a fix or board quirk is already posted upstream, prefer a tightly scoped in-tree kernel patch over a forked out-of-tree module. Keep `linux-omarchy` and `linux-omarchy-eevdf` in parity for x86_64 changes.

## Why Omarchy does not sign every DKMS driver

Under UEFI Secure Boot, `linux-omarchy`, `linux-omarchy-eevdf`, and `linux-omarchy-aarch64` enforce `integrity` kernel lockdown (`CONFIG_LOCK_DOWN_IN_EFI_SECURE_BOOT=y`). These kernels verify module signatures against `.secondary_trusted_keys` (`CONFIG_SECONDARY_TRUSTED_KEYRING_SIGNED_BY_BUILTIN=y`), which trusts only built-in keys and keys signed by them. Only two built-in keys exist:

1. The ephemeral per-build kernel key (`CONFIG_MODULE_SIG_KEY="certs/signing_key.pem"`), used for in-tree modules and discarded after each build.
2. Omarchy's dedicated module-signing certificate (`certs/omarchy-modules.pem` via `CONFIG_SYSTEM_TRUSTED_KEYS`; see [`release/modules-ca/README.md`](../release/modules-ca/README.md)), used at publish time for the approved out-of-tree module recipes.

Both `CONFIG_MODVERSIONS` and `CONFIG_MODULE_FORCE_LOAD` are disabled, so each module requires an exact `vermagic` match. `CONFIG_INTEGRITY_MACHINE_KEYRING` is disabled and no `.platform` keyring fallback patch is carried, so neither user-enrolled MOKs nor UEFI `db` keys can authorize kernel modules on Omarchy's signed kernels. Our `rhboot/shim-review` submission and Easy Anti-Cheat Linux v2 rely on this trust boundary. Unsigned platform kernels (`linux-omarchy-cix`, `linux-t2`, and `linux-aurora`) are outside the signed Secure Boot chain and do not use these module recipes.

Every centrally signed module runs in Ring 0 under lockdown and shares Omarchy's trust chain. Each out-of-tree driver also adds ongoing build, compatibility, and security maintenance across every kernel update and variant.

## Admission criteria

Open an issue and get maintainer approval before opening a PR that adds a new signed out-of-tree module. A candidate must meet all three criteria:

1. **Essential hardware enablement, not tuning.** Without the module, a primary device fails to work (GPU, display output, camera, network, audio, or input). Fan-curve overrides, undervolting, RGB control, and extra sensor telemetry do not qualify when hardware already runs safely on BIOS defaults.
2. **Broad demand or target hardware need, with no timely upstream path.** The module serves a large share of Secure Boot users or certified target hardware. No mainline kernel or `linux-firmware` fix is landing soon.
3. **Clean Ring 0 security and named maintenance.** The driver is vendor-backed or actively maintained upstream under a compatible license, with a maintainer committed to keeping it building across kernel updates. Drivers that weaken Secure Boot lockdown, expose raw hardware-poking interfaces (such as arbitrary AML execution via `acpi_call`, raw MSR or SMU writers, or firmware-patching modules), or bypass ACPI resource conflicts do not qualify.

Modules that fail these criteria will not be signed centrally, even when a PR builds cleanly.

## Currently signed out-of-tree modules

| Module | Architectures | Reason |
|---|---|---|
| `nvidia-open` | `x86_64`, `aarch64` | Primary GPU driver for Turing and newer NVIDIA GPUs |
| `nvidia-580xx` | `x86_64` | Primary GPU driver for Maxwell, Pascal, and Volta NVIDIA GPUs |
| `ipu7` | `x86_64` | Laptop camera enablement on Intel Panther Lake systems |
| `v4l2loopback` | `x86_64`, `aarch64` | Virtual camera device required by camera relay and video apps |
| `openrazer` | `x86_64` | Hardware and peripheral support for Razer laptops and devices |
| `xpadneo` | `x86_64`, `aarch64` | Bluetooth Xbox controller driver |
| `evdi` | `x86_64` | DisplayLink docks and USB displays (alongside `evdi-dkms`, which still provides `libevdi`) |

These modules build in dedicated lockstep recipes (`linux-omarchy-modules`, `linux-omarchy-aarch64-modules`, and `linux-omarchy-eevdf-modules`), pinned to exact kernel `pkgver-pkgrel` versions and signed at publish time via `bin/module-sign-pkg` (tracked in [`helpers/signing-targets.json`](../helpers/signing-targets.json)).

## Options for unsigned DKMS modules

If you rely on a DKMS module that Omarchy does not sign (such as `it87`, `nct6687d`, `asrock-nct6683`, `ryzen_smu`, `virtualbox`, or `zfs`), use one of these options:

1. **Disable Secure Boot when you do not need it.** Follow [Turn off Secure Boot](https://github.com/omacom/omarchy/blob/quattro/manual/49-security.md#turn-off-secure-boot) (suspend BitLocker in Windows first if dual-booting, disable Secure Boot in UEFI, run `sudo omarchy boot secure disable`, and reboot into the regenerated boot entry). Once booted without `lockdown=integrity`, DKMS modules build and load normally.
2. **Run a self-managed kernel under your own key.** Build and sign your own kernel with your own module-signing key or keyring settings, enroll your signing key in UEFI `db` (or as a MOK under `shim`), and manage its ESP boot entry and drivers outside `omarchy-boot-sync` (which publishes only Omarchy-CA-signed entries while Secure Boot mode is active).

Omarchy's signed kernels ignore both `.machine` (MOK) and `.platform` (UEFI `db`) keyrings for module verification, so enrolling custom boot keys lets you boot alternate kernels without weakening module verification on `linux-omarchy`.
