# microsoft-surface-pro-12th-edition-support

Hardware support for the Microsoft Surface Pro 12th Edition (13-inch, Snapdragon X2 Plus `X2P-64-100` / X2 Elite `X2E-78-100`, both OLED `microsoft,surface-pro-12th-edition` and LCD `microsoft,surface-pro-12th-edition-lcd`) that no upstream package carries yet.

The ADSP, CDSP and Iris video firmware come from the `microsoft-surface-pro-12th-edition-firmware` dependency, which installs Microsoft's signed images from Microsoft's driver download into `qcom/glymur/microsoft/surface-pro-12th-edition/`.

## Contents

- **Wi-Fi board data** (`ath12k/WCN7850/hw2.0/board.bin`): the tablet's WCN7850 reports generic identifiers (subsystem `17cb:1107`, board-id 255) that match no record in `linux-firmware`'s `board-2.bin`, so Wi-Fi fails to load board data. The build extracts Qualcomm's reference-design record (`subsystem-device=3378`) unmodified from `linux-firmware-atheros` and verifies its size and SHA-256, the same record used by `microsoft-surface-pro-11-support` and `microsoft-surface-laptop-8-support`.
- **Audio**
  - The AudioReach topology (`qcom/glymur/GLYMUR-Microsoft-Surface-Laptop-8-tplg.bin`), built from `GLYMUR-Microsoft-Surface-Laptop-8.m4` against pinned `linux-msm/audioreach-topology` source and verified against the pinned SHA-256 for the shared two-WSA8845-speaker, two-DMIC layout.
  - ALSA UCM routing for the two speakers and two internal microphones, linked from `conf.d/glymur/` by both the card's DMI long name (`MicrosoftCorporation-SurfacePro13in12thEdSnapdragon-124I00138T000M0000000F0`) and the card model name fallback. `FixedBootSequence` sets `WSA WSA_RX0/1 Digital Volume` to `100%` (the kernel ceiling: `84` / `0 dB` with `linux-omarchy>=7.3.6-48`, `81` / `-3 dB` without it) on every boot, and `HiFi.conf` omits `PlaybackMixerElem` so PipeWire scales volume smoothly in software instead of driving the flat `PA Volume` `0..6` floor.
  - **Speaker tuning and protection** (`pipewire.conf.d/50-surface-pro-12th-edition-speakers.conf`, `wireplumber.conf.d/51-surface-pro-12th-edition-speakers.conf`, `/usr/lib/surface-pro-12th-edition-support/dolby2pipewire.py`): a PipeWire filter chain, `"Internal speakers"`, that becomes the default sink in front of the hidden raw hardware sink (`Audio/Sink/Internal`, started at unity gain `device.routes.default-sink-volume = 1.0` with `api.alsa.soft-mixer = true`). Generated from Microsoft's Windows Dolby DAX3 tuning (`QCASD_DEV_0FCD_SUBSYS_MSHW0787_REV_0C_AUCD_SUBSYS_MSHW0787.xml`, tuning version 22, profile `music`), it applies the 20-band per-channel speaker correction EQ, the `+6.0 dB` volume maximizer, and a 96 dB/octave Linkwitz-Riley crossover with per-band brickwall limiters matching Windows' regulator bass ceilings (`47 Hz -11.6 dB`, `141 Hz -14.4 dB`, `234-328 Hz -17.6 dB`, `469 Hz -11.0 dB`, `656 Hz -8.3 dB`, `844 Hz -7.0 dB`, above `933 Hz -0.5 dBFS`) plus a `-0.5 dBFS` output limiter, followed by master volume attenuation mapped via `capture.volumes` and clamped to `[0.0, 1.0]` so the volume slider scales every band evenly and cannot exceed unity. Lowering the gain in the chain is always safe; raising a ceiling is not.
- **Cameras**: a WirePlumber rule (`50-surface-pro-12th-edition-cameras.conf`) that hides the monochrome infrared sensor (`/base/soc@0/cci@ac15000/i2c-bus@0/camera@60`, `st,vd55g0`) from camera pickers so apps see only the front and rear RGB cameras (provided by libcamera through `pipewire-libcamera`), plus a Simple-IPA tuning file (`/usr/share/libcamera/ipa/simple/imx681.yaml`) giving libcamera the measured IMX681 black level (`64` at 10 bits, `4096` in libcamera's 16-bit scale) for the front camera.
- **Firmware the boot firmware starts**: a `qcom-firmware-extract` board list for both `microsoft,surface-pro-12th-edition` and `microsoft,surface-pro-12th-edition-lcd` naming the SOCCP pair (which UEFI starts before Linux) and the two USB4 router images.
- **USB4 router firmware**: `surface-pro-12th-edition-usb4-firmware` extracts the two verified USB4 host router firmware images from Windows' `QcUsb4Filter8480.sys` into `/usr/lib/firmware/updates/qcom/glymur/surface-pro-12th-edition/`. Both hashes match the images shipped in `SurfacePro12withSnapdragon_Win11_28000_26.091.14453.0.msi`. `/etc/mkinitcpio.conf.d/60-surface-pro-12th-edition-usb4.conf` adds both paths to the initramfs `FILES` array because `thunderbolt_qcom` probes early and its `MODULE_FIRMWARE` entries only name the Surface Laptop 8 paths. Manual runs prefer `omarchy-boot-rebuild` so systemd-boot receives the updated boot images. If that command is absent, the tool tries `limine-update` then `mkinitcpio -P`. A failed rebuild stops the run. Pacman hooks (`80-surface-pro-12th-edition-usb4-retire.hook` and `81-surface-pro-12th-edition-usb4-retire-on-upgrade.hook`) run `surface-pro-12th-edition-usb4-firmware --retire --no-rebuild` to remove unchanged copies from `/usr/lib/firmware/updates` once packaged firmware under `/usr/lib/firmware` ships those paths.
- **Sleep and USB runtime PM**: `s2idle` drop-in (`MemorySleepMode=s2idle`), USB controller/PHY runtime-PM udev rules so the SoC reaches CX power collapse in `s2idle`, and a `systemd-sleep` hook that stops active `iptsd@*.service` instances before suspend and restarts those instances on resume.
- **Touch input**: On the 13-inch X2 Elite with the ELAN `04f3:4504` digitizer, Linux delivers finger input through `hid-multitouch` over I²C. The separate tablet interface advertises pen support. Confirm pen input with a stroke before relying on it.
- **Wi-Fi PCIe ASPM workaround**: udev rule (`60-surface-pro-12th-edition-ath12k-aspm.rules`) disabling PCIe ASPM L1/L1.1/L1.2 on the WCN7850 (`17cb:1107`) on both `add` and `bind` (because `ath12k_wifi7_pci` re-enables L1 during bind) to prevent sustained downloads from stalling.
- **Wi-Fi and Bluetooth addresses**: come from the `microsoft-surface-snapdragon-addresses` dependency.

## Retirement

- Board data: drop once `linux-firmware` carries a Surface Pro 12th Edition entry.
- Topology and UCM: drop once `audioreach-topology` and `alsa-ucm-conf` ship Surface Pro 12th Edition profiles.
- USB4 router firmware tool: drop once Qualcomm publishes the router firmware in `linux-firmware`.
- Camera tuning (`imx681.yaml`): drop once libcamera ships upstream Simple-IPA tuning for `imx681`.
- Wi-Fi PCIe ASPM rule: drop once `ath12k` or the PCIe host driver handles WCN7850 L1 substates on Mahua without stalling.

## Licences

- Packaging and configuration: MIT. `extract-ath12k-board.py` and `dolby2pipewire.py` are adapted from Brandon Williams' MIT-licensed tools in `microsoft-surface-pro-11-support`.
- Topology source and UCM files: BSD-3-Clause, from `audioreach-topology` and `alsa-ucm-conf`.
- Board data: Qualcomm Atheros' `linux-firmware` licence.
- Camera tuning (`imx681.yaml`): CC0-1.0.
