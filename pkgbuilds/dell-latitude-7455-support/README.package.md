# dell-latitude-7455-support

System plumbing for the Dell Latitude 7455 (Snapdragon X Elite) front camera:

- **Shared camera relay plumbing (`qualcomm-camera-relay`):** Pulls in `v4l2loopback` (`Front Camera` at `/dev/video50`), the `/dev/dma_heap/system` uaccess rule, the Hamoa CAMSS WirePlumber hide rule (`platform-acb7000.isp`), and the `libcamera`/GStreamer dependencies.
- **WirePlumber sensor cleanup (`50-latitude-7455-cameras.conf`):** Hides the raw OV02E10 `libcamera` entry owned by the relay.

The sensor node itself is a `linux-omarchy-dtbs` patch. The webcam relay and image defaults live in userland via `omarchy-camera-tuning` (`omacom/omarchy`). This package does not ship an OV02E10 colour profile.
