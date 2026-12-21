# ASUS Vivobook S16 S3607NA front camera

The Snapdragon X2 model uses an OV02C10 connected to CAMSS. Omarchy's
on-demand camera relay sends the processed RGB sensor image to a V4L2
loopback named "Vivobook Front Camera". Load the loopback at boot and give
the active local session access to the system DMA heap for libcamera.

This package assumes the S3607NA device tree with the privacy indicator
and 180 degree mount rotation. The relay and image settings live in Omarchy.
After a reboot, use `omarchy camera tuning on` to apply the profile on an
existing installation. Check for a custom v4l2loopback configuration or a
device already using video50 before installing.
