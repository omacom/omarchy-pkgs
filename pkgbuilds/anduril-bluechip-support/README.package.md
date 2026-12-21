# anduril-bluechip-support

System plumbing for the Anduril BlueChip (Snapdragon X2 Elite / Glymur, board NY4P9):

- **Loopback module options (`bluechip-camera.conf`):** Configures `v4l2loopback` (`video_nr=50`, `card_label="Front Camera"`, `exclusive_caps=1`) and pulls in `v4l2-relayd`, `v4l2loopback-dkms`, `v4l-utils`, and `gst-plugin-libcamera`.
- **DMA heap udev rule (`70-bluechip-camera.rules`):** Grants the active desktop user `uaccess` on `/dev/dma_heap/system` so `libcamera`'s software ISP and Omarchy's userland camera relay run without root.
- **WirePlumber picker cleanup (`50-bluechip-cameras.conf`):** Hides the raw OV08X40 `libcamera` entry owned by the relay and the 16 raw `qcom-camss` (`platform-acb6000.isp`) nodes.
- **Power management and deep sleep (`qualcomm-glymur-power`):** Pulls in the shared Glymur USB/PHY runtime PM rules, PCIe Wi-Fi wakeup policy, `MemorySleepMode=s2idle`, and `qualcomm-glymur-sleep` hook.
- **Boot-started SOCCP firmware (`anduril,bluechip.list`):** Installs a `qcom-firmware-extract` `provided.d` list naming `qcom/glymur/soccp.mbn` and `qcom/glymur/soccp_dtb.mbn`, which the board's own boot firmware starts before Linux attaches to it, so the installer and `qcom-firmware-extract` do not look for them in Windows or warn that firmware is missing.

The webcam relay, `libcamera` sensor tuning (`ov08x40.yaml`), and `gamma`/`contrast`/`saturation` defaults live in userland via `omarchy-camera-tuning` (`omacom/omarchy`), so tunings can be adjusted without rebuilding this package.
