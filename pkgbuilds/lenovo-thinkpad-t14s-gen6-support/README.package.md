# lenovo-thinkpad-t14s-gen6-support

Hardware support for the Lenovo ThinkPad T14s Gen 6 Snapdragon (`21N1`/`21N2`, Snapdragon X Elite / X1E, `lenovo,thinkpad-t14s`) not yet carried upstream:

- **Camera picker cleanup (`50-lenovo-thinkpad-t14s-gen6-cameras.conf`):** Hides the raw OV02C10 `libcamera` sensor path (`/base/soc@0/cci@ac16000/i2c-bus@1/camera@36`) owned by Omarchy's userland camera relay, and the raw X1E CAMSS capture nodes (`platform-acb7000.isp`), so apps see only the relayed `Front Camera` loopback device.
- **Shared Qualcomm camera relay (`qualcomm-camera-relay`):** Pulls in the shared `v4l2loopback` (`video_nr=50`, `Front Camera`) and `/dev/dma_heap/system` `uaccess` plumbing.
