# dell-latitude-7455-support

System plumbing for the Dell Latitude 7455 (Snapdragon X Elite) front camera:

- **Loopback module config (`latitude-7455-camera.conf`):** Loads and configures `v4l2loopback` (`video_nr=42`, `card_label="Front Camera"`, `exclusive_caps=1`, `max_buffers=4`) and pulls in `gst-plugin-libcamera`, `gst-plugins-base`, `gst-plugins-good`, `v4l-utils` and `V4L2LOOPBACK-MODULE`.
- **DMA heap udev rule (`70-latitude-7455-camera.rules`):** Grants the active desktop user `uaccess` on `/dev/dma_heap/system` so `libcamera`'s software ISP and Omarchy's userland camera relay run without root.
- **WirePlumber picker cleanup (`50-latitude-7455-cameras.conf`):** Hides the raw OV02E10 `libcamera` entry owned by the relay, and the raw `qcom-camss` (`platform-acb7000.isp`) nodes.

The sensor node itself is a `linux-omarchy-dtbs` patch. The webcam relay and image defaults live in userland via `omarchy-camera-tuning` (`omacom/omarchy`). libcamera has no OV02E10 colour profile, so the picture uses the uncalibrated software ISP.
