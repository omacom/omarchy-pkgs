# omarchy-googlebook-firmware

Native AP + EC firmware updater CLI and post-boot confirmation service for
Snapdragon Googlebooks (`google,mica`) running Omarchy.

## Usage

```sh
# Check running AP/EC firmware versions, active slot (A/B), and NVRAM state
omarchy-googlebook-fw-update status

# Stage an official 32 MiB AP image into the inactive bank and arm a 6-try trial boot
sudo omarchy-googlebook-fw-update stage /path/to/ap.bin

# Confirm the newly booted bank permanently after reboot (also run by systemd unit)
sudo omarchy-googlebook-fw-update confirm
```

## Safety model

Requires the bounded `mica-fw-flash` kernel driver (`linux-omarchy>=7.3.8-19` and
`linux-omarchy-dtbs>=7.3-177`). The kernel driver locks out `WP_RO` (`[0, 0x800000)`)
and whichever RW bank booted the kernel, exposing only `inactive_bank` and
append-only `nvram`. Body (`FW_MAIN` + `RW_FWID`) is staged and SHA-256 verified
before `VBLOCK` is written; if the new bank fails to boot or confirm within 6
tries, Depthcharge automatically falls back to the previous bank.
