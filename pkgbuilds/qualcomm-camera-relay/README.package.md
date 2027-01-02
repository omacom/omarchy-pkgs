# qualcomm-camera-relay

Shared system plumbing for Omarchy's userland camera relay (`omarchy-camera-tuning`) on Qualcomm Snapdragon laptops, depended on by board support packages:

- **Loopback webcam (`qualcomm-camera-relay.conf` in `modprobe.d` & `modules-load.d`):** Loads and configures `v4l2loopback` (`video_nr=50`, `card_label="Front Camera"`, `exclusive_caps=1`, `max_buffers=4`) and pulls in `wireplumber`, `libcamera`, `gst-plugin-libcamera`, `gst-plugins-base`, `gst-plugins-good`, `V4L2LOOPBACK-MODULE`, and `v4l-utils`.
- **DMA heap udev rule (`70-qualcomm-camera-relay.rules`):** Grants the active desktop user `uaccess` on `/dev/dma_heap/system` so `libcamera`'s software ISP and Omarchy's userland camera relay run without root.
- **WirePlumber CAMSS cleanup (`50-qualcomm-camera-relay.conf`):** Hides the raw Qualcomm Glymur/Mahua (`platform-acb6000.isp`) and Hamoa (`platform-acb7000.isp`) CAMSS capture nodes from camera pickers. Board support packages hide their own board-specific `libcamera` sensor paths.
- **Late relay startup:** If WirePlumber probes the Front Camera loopback before graphical login, it sees only video output. The V4L2 hook watches for the relay's control socket, created after the initial frame, then asks only that output-only loopback to report its capabilities again. A capture-capable device needs no intervention. Neither audio nor the session manager restarts.
