# asus-zenbook-a14-ux3407na-support

System plumbing for the ASUS Zenbook A14 X2 (UX3407NA, Snapdragon X2 Elite / Glymur):

- **Loopback module config (`zenbook-a14-ux3407na-camera.conf`):** Loads and configures `v4l2loopback` (`video_nr=50`, `card_label="Front Camera"`, `exclusive_caps=1`, `max_buffers=4`) and pulls in `gst-plugin-libcamera`, `gst-plugins-base`, `gst-plugins-good`, `v4l-utils` and `V4L2LOOPBACK-MODULE`.
- **DMA heap and IR emitter udev rules (`70-zenbook-a14-ux3407na-camera.rules`):** Grants the active desktop user `uaccess` on `/dev/dma_heap/system` so `libcamera`'s software ISP and Omarchy's userland camera relay run without root, keeps the PMH0101 `ir:flash*` emitter off on probe, and gives the `video` group write access to its brightness control.
- **WirePlumber picker cleanup (`50-zenbook-a14-ux3407na-cameras.conf`):** Hides the monochrome HM1092 IR camera, the raw OV02C10 `libcamera` entry owned by the relay, and the 16 raw `qcom-camss` (`platform-acb6000.isp`) nodes.
- **Active/idle power management (`90-asus-zenbook-a14-ux3407na-power.rules`):** Enables runtime PM auto-suspend on idle Qualcomm USB controllers (`dwc3-qcom`), `xhci-hcd`, and QMP USB/combo PHYs (`qcom-qmp-combo-phy`, `qcom-qmp-usb-phy`) so unused USB/PHY GDSCs power down at idle and drop CX from nominal (DMI-guarded for `UX3407NA` and skipped on live ISO boots).

The webcam relay, `libcamera` sensor tuning (`ov02c10.yaml`), indoor sensor `digital_gain`, and `gamma`/`contrast`/`saturation` defaults live in userland via `omarchy-camera-tuning` (`omacom/omarchy`), so tunings can be adjusted without rebuilding this package.
