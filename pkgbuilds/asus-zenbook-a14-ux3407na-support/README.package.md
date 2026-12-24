# asus-zenbook-a14-ux3407na-support

System plumbing for the ASUS Zenbook A14 X2 (UX3407NA, Snapdragon X2 Elite / Glymur):

- **Shared camera relay plumbing (`qualcomm-camera-relay`):** Pulls in `v4l2loopback` (`Front Camera` at `/dev/video50`), `/dev/dma_heap/system` uaccess udev rule, Glymur CAMSS WirePlumber hide rule, and the `libcamera`/GStreamer dependencies.
- **IR emitter udev rule (`70-zenbook-a14-ux3407na-camera.rules`):** Keeps the PMH0101 `ir:flash*` emitter off on probe and gives the `video` group write access to its brightness control.
- **WirePlumber sensor cleanup (`50-zenbook-a14-ux3407na-cameras.conf`):** Hides the monochrome HM1092 IR camera and the raw OV02C10 `libcamera` entry owned by the relay.
- **WirePlumber speaker soft-mixer (`60-zenbook-a14-ux3407na-soft-volume.conf`):** Forces `api.alsa.soft-mixer = true` on the built-in audio card so PipeWire scales speaker volume smoothly instead of driving the flat WSA8845 `PA Volume` floor.
- **Power management and deep sleep (`qualcomm-glymur-power`):** Pulls in the shared Glymur USB/PHY runtime PM rules, PCIe Wi-Fi wakeup policy, `MemorySleepMode=s2idle`, and `qualcomm-glymur-sleep` hook.
- **USB-A hotplug (`91-zenbook-a14-ux3407na-usb-a.rules`):** Keeps `a400000.usb`, its xHCI host and root hubs awake so USB 3 insertion is detected (#6530). This may increase idle power. USB-C, downstream devices and system sleep policy are unchanged. To test without this workaround, mask the rule with a same-named symlink to `/dev/null` in `/etc/udev/rules.d/` and reboot.

The webcam relay, `libcamera` sensor tuning (`ov02c10.yaml`), indoor sensor `digital_gain`, and `gamma`/`contrast`/`saturation` defaults live in userland via `omarchy-camera-tuning` (`omacom/omarchy`), so tunings can be adjusted without rebuilding this package.
