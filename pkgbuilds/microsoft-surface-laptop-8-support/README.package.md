# microsoft-surface-laptop-8-support

Hardware support for the Microsoft Surface Laptop 8 with Snapdragon X2 Elite, 13.8-inch (`microsoft,surface-laptop-8-13p8`) and 15-inch (`microsoft,surface-laptop-8-15`), that no upstream package carries yet. `linux-omarchy` carries the 13.8-inch model's kernel patches and device tree from 7.3-4, and the 15-inch model's from 7.3-30, on the 13.8-inch tree. The two sizes share the board apart from the panel and touchscreen.

The DSP firmware comes from the `microsoft-surface-laptop-8-firmware` dependency, which installs Microsoft's signed ADSP and CDSP images from Microsoft's driver download in `qcom/glymur/microsoft/mahua/`, the folder Qualcomm's posted tree names. `linux-omarchy` loads them from there from 7.3-17, with or without Windows on the disk.

## Contents

- **Wi-Fi board data** (`ath12k/WCN7850/hw2.0/board.bin`): the laptop's WCN7850 reports generic identifiers (subsystem `17cb:1107`, board-id 255) that match no record in linux-firmware's `board-2.bin`, so Wi-Fi fails to load board data. The build extracts one record, unmodified, from the installed `linux-firmware-atheros` and checks its size and SHA-256. It is the record `microsoft-surface-pro-11-support` uses: Qualcomm's own reference-design board (`subsystem-device=3378`), not Surface calibration, with RF and regulatory tables for a different antenna design. Windows uses board data of its own that linux-firmware does not carry. With this record and linux-firmware's Wi-Fi firmware, the laptop connects on 6 GHz at 320 MHz.
- **Audio**
  - The AudioReach topology (`qcom/glymur/GLYMUR-Microsoft-Surface-Laptop-8-tplg.bin`), built from `GLYMUR-Microsoft-Surface-Laptop-8.m4` against pinned `linux-msm/audioreach-topology` source and checked against the SHA-256 of the binary validated on the laptop. It is the Glymur reference design's topology with two playback channels on the laptop's single WSA bus.
  - The topology also carries a headphone stream (MultiMedia3 on `RX_CODEC_DMA_RX_0`) and a headset microphone stream (MultiMedia4 on `TX_CODEC_DMA_TX_3`) for the WCD9378 jack codec. The UCM profile offers Headphones and Headset only where the device tree describes the codec. The binary is identical to the one `asus-zenbook-a14-ux3407na-audio` ships for the same codec.
  - ALSA UCM routing for the two speakers and the microphones, derived from alsa-ucm-conf's Glymur reference profile and linked from `conf.d/glymur/` by the card's DMI long name, once per size. It sets a fixed hardware ceiling and leaves volume to software attenuation.
- **Device tree selection**: a hardware-ID file that lets systemd-stub pick the laptop's device tree from the UKI by its SMBIOS identity.
- **Firmware the boot firmware starts**: a `qcom-firmware-extract` board list for each size naming the SOCCP pair (battery, charging and USB-C), which the laptop's boot firmware starts before Linux and no Windows driver package carries, so once this package is installed the extractor neither searches for it nor reports it missing. The installer runs the extractor before it installs this package, so that first run still lists them.
- **USB4 router firmware**: each USB-C port has a USB4 host router, and the two take different firmware images, which exist only inside Qualcomm's Windows USB4 driver (`QcUsb4Filter8480.sys`), so neither linux-firmware nor `qcom-firmware-extract` has them. `surface-laptop8-usb4-firmware` finds the driver in the Windows driver store, read-only, and copies out the two router images tested on this laptop, identified by their load-record layout and SHA-256; a port whose image is not in the driver stays without USB4. The images are the same in Microsoft's, HP's and ASUS's packages. The router driver asks for an image once while still in the initramfs, so the tool rebuilds the boot images, and the board list tells `qcom-firmware-extract` not to look for them. The second port's router also needs `linux-omarchy`'s router 1 patches and the `linux-omarchy-dtbs` built from them; a machine set up before this package's 1-7 has only the first port's image until the tool is run again.
- **Sleep**: s2idle, which reaches the SoC's low-power states, instead of the firmware's PSCI suspend, which returns at once; and a udev rule that lets idle USB controllers and PHYs runtime suspend, without which the SoC never collapses CX in s2idle.
- **USB-A wakeup**: a udev rule that turns off wakeup on the USB-A port's controller (`a400000.usb`). While the system sleeps, `dwc3-qcom` arms a wake interrupt for any device on a port of a controller that may wake the system, even when that device has wakeup turned off, and a wireless receiver there woke the laptop from s2idle every 5 minutes; on one morning the laptop woke 134 times in 1 h 40 min with it plugged in. With the rule, a device on the USB-A port cannot wake the laptop, and the controller is shut down for sleep, so devices on the port are reset when the laptop wakes. The lid, the power button and the USB-C controllers are not changed. To get USB-A wake back, mask the rule with `ln -s /dev/null /etc/udev/rules.d/60-surface-laptop8-usb-wakeup.rules` and reboot.
- **Touchpad**: a libinput quirk for the ELAN 3370 that both sizes carry (`04F3:3370` on i2c), which reports force rather than contact size, so light touches register. It has one section per model, each matched by the model's DMI product name. Without it the pointer does not move on a light touch, while clicks and firm presses work.
- **Front camera**: the plumbing for Omarchy's userland camera relay comes from the `qualcomm-camera-relay` dependency (a `v4l2loopback` device, "Front Camera" at `/dev/video50`, loaded at boot, the `/dev/dma_heap/system` udev uaccess rule, and the WirePlumber rule hiding raw Glymur CAMSS nodes), paired with a board WirePlumber rule here hiding the raw OV02C10 so camera pickers list only the relayed camera. The colour tuning comes from the `microsoft-surface-laptop-8-camera-tuning` dependency, built from Microsoft's Windows tuning for this camera. The 15-inch model's device tree carries the same camera node, and Windows uses the same tuning on it; the relay has been checked on the 13.8-inch model only.
- **Wi-Fi and Bluetooth addresses**: come from the `microsoft-surface-snapdragon-addresses` dependency.

## Not covered

- **USB4 with BitLocker on**: the Windows partition cannot be read; turn BitLocker off in Windows and run `surface-laptop8-usb4-firmware` again.
- **USB4 after a full-disk install**: with Windows erased there is no driver to copy the router firmware from; `surface-laptop8-usb4-firmware FILE` takes a saved copy of `QcUsb4Filter8480.sys`.

## Retirement

- Board data: drop once linux-firmware carries a Surface Laptop 8 entry.
- Topology and UCM: drop once audioreach-topology and alsa-ucm-conf ship Surface Laptop 8 profiles.
- Hardware-ID file: drop once systemd ships one for this model.
- Touchpad quirk: drop once libinput ships it.
- USB4 router firmware tool: drop once Qualcomm publishes the router firmware in linux-firmware.
- Camera plumbing: drop once libcamera-aware apps no longer need a V4L2 webcam, or Omarchy relays cameras another way.
- USB-A wakeup rule: drop once a device left idle in the USB-A port no longer wakes the laptop on its own with the controller's wakeup on.

## Licences

- Packaging and configuration: MIT. `extract-ath12k-board.py` is Brandon Williams' (MIT), from `microsoft-surface-pro-11-support`.
- Topology source and UCM files: BSD-3-Clause, from audioreach-topology and alsa-ucm-conf.
- Board data: Qualcomm Atheros' linux-firmware licence.

All licence texts are installed under `/usr/share/licenses/microsoft-surface-laptop-8-support/`.
