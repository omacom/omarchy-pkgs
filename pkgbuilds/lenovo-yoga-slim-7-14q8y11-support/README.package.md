# lenovo-yoga-slim-7-14q8y11-support

Hardware support for the Lenovo Yoga Slim 7 14Q8Y11 (`83QR`, Snapdragon X2 Plus / Kalambo, `lenovo,yoga-slim7x-gen11-kalambo`) not yet carried upstream:

- **Camera picker cleanup (`50-lenovo-yoga-slim-7-14q8y11-cameras.conf`):** Hides the raw OV08X40 `libcamera` sensor path (`/base/soc@0/cci@ac16000/i2c-bus@1/camera@10`) owned by Omarchy's userland camera relay so apps see only the relayed `Front Camera` loopback device.
- **Shared Qualcomm camera relay (`qualcomm-camera-relay`):** Pulls in the shared `v4l2loopback` (`video_nr=50`, `Front Camera`), `/dev/dma_heap/system` `uaccess`, and raw Glymur CAMSS WirePlumber hiding rules.
- **Camera privacy switch (`lenovo-yoga-slim-7-14q8y11-camera-switch`):** The switch on the side is electronic and does nothing to the camera itself; the kernel reports it as `SW_CAMERA_LENS_COVER`. While it is engaged, a system service sets the OV08X40 to its test pattern, so every app gets colour bars instead of the picture, also during a stream. A udev rule starts it when the camera appears. It is a software block for ordinary apps, not a cut wire: any program of the logged-in user can reset the test pattern, and nothing blocks the camera while the service is not running. The camera light still follows the stream.
