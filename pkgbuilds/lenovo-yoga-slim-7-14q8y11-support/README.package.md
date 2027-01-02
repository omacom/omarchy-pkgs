# lenovo-yoga-slim-7-14q8y11-support

Hardware support for the Lenovo Yoga Slim 7 14Q8Y11 (`83QR`, Snapdragon X2 Plus / Kalambo, `lenovo,yoga-slim7x-gen11-kalambo`) not yet carried upstream:

- **Camera picker cleanup (`50-lenovo-yoga-slim-7-14q8y11-cameras.conf`):** Hides the raw OV08X40 `libcamera` sensor path (`/base/soc@0/cci@ac16000/i2c-bus@1/camera@10`) owned by Omarchy's userland camera relay so apps see only the relayed `Front Camera` loopback device.
- **Shared Qualcomm camera relay (`qualcomm-camera-relay`):** Pulls in the shared `v4l2loopback` (`video_nr=50`, `Front Camera`), `/dev/dma_heap/system` `uaccess`, and raw Glymur CAMSS WirePlumber hiding rules.
