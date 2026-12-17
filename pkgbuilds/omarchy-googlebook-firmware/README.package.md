# omarchy-googlebook-firmware

Native AP + EC firmware updater CLI and post-boot confirmation service for
Snapdragon Googlebooks (`google,mica`) running Omarchy.

The kernel leaves flash access disabled on ordinary boots. This package does
not enable it. The CLI requires one device bound to the dedicated Mica flash
driver. The service runs only when its NVRAM interface is present at startup.
A trial needs the same driver and write opt-in after reboot for confirmation.
On a normal boot with both recorded slots matching the running bank, an
UNKNOWN result and zero retries, the service reports `no_trial` and leaves
NVRAM unchanged. Manual `confirm` still requires a trial or a confirmed bank.

## Usage

```sh
# Check running AP/EC firmware versions, active slot (A/B), and NVRAM state
sudo omarchy-googlebook-fw-update status

# Stage an official 32 MiB AP image into the inactive bank and arm a 6-try trial boot
sudo omarchy-googlebook-fw-update stage /path/to/ap.bin

# Confirm the newly booted bank permanently after reboot (also run by systemd unit)
sudo omarchy-googlebook-fw-update confirm
```

## Safety model

Staging and confirmation share a fixed system lock. Staging always reads the
running version from the live device tree.

Only use a trusted, independently verified image for this model. The tool
checks the layout and both firmware IDs. Readback hashes verify the write,
not the origin or signature of the input. `--force` permits the same version
and still requires matching Mica model IDs.

Requires the bounded `mica-fw-flash` kernel driver (`linux-omarchy>=7.3.8-19` and
`linux-omarchy-dtbs>=7.3-179`). The kernel driver locks out `WP_RO` (`[0, 0x800000)`)
and whichever RW bank booted the kernel, exposing only `inactive_bank` and
append-only `nvram`. The updater verifies the SHA-256 of the staged body
(`FW_MAIN` + `RW_FWID`) before writing `VBLOCK`.

The sixth trial boot shows `TRYING` with zero retries left. You can still
confirm that boot when both recorded slots match the running bank. Staging
another image remains blocked during the trial, even with `--force`, to
preserve the fallback bank. Without confirmation, the next boot after the
sixth attempt falls back to the previous bank.
