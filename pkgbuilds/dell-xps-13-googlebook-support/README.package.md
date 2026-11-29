# dell-xps-13-googlebook-support

Hardware support for the Dell XPS 13 9345 Googlebook (`google,mica`, "Mica"),
the XPS 13 9345 with Chrome OS firmware and the Snapdragon X Elite
X1E-80-100. Omarchy's Dell hardware setup installs it when the device tree
says `google,mica`.

## What it installs

- `/usr/lib/firmware/qcom/x1e80100/X1E80100-Google-Mica-tplg.bin`: a link to
  linux-firmware's `X1E80100-Dell-XPS-13-9345-tplg.bin`. The tree names the
  sound card `X1E80100-Google-Mica`, and the Googlebook's four speakers and two
  lid microphones are wired as the Windows XPS 13 9345's are, so the card
  takes that laptop's AudioReach topology.

## What comes from elsewhere

- The kernel fixes for the Chrome EC on SPI, the firmware-lit panel, the ADSP
  at EL2 and the battery's units: `linux-omarchy` (`2460` to `2464`).
- The device tree, `x1e80100-google-mica`: `linux-omarchy-dtbs` (`0079`).
- The boot images Depthcharge reads: `omarchy-googlebook-boot`.
- The ADSP and other DSP firmware: `qcom-firmware-extract`, which copies the
  board-signed images from the Googlebook's own `modem_a` partition.
- The UCM profile (`Qualcomm/x1e80100/Google-Mica.conf`): `alsa-ucm-conf`.
