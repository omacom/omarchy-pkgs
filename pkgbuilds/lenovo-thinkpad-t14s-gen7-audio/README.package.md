# lenovo-thinkpad-t14s-gen7-audio

7-FE AudioReach topology for the Lenovo ThinkPad T14s Gen 7 (Snapdragon X2 Elite / Mahua, types 22A7/22A8):

- `MultiMedia1` -> `WSA_CODEC_DMA_RX_0` (2x WSA8845 speakers)
- `MultiMedia2` <- `VA_CODEC_DMA_TX_0` (2x internal DMICs)
- `MultiMedia3` -> `DISPLAY_PORT_RX_0` (USB-C DP0)
- `MultiMedia4` -> `DISPLAY_PORT_RX_1` (USB-C DP1)
- `MultiMedia5` -> `RX_CODEC_DMA_RX_0` (WCD9378 3.5 mm headphones)
- `MultiMedia6` <- `TX_CODEC_DMA_TX_3` (WCD9378 3.5 mm headset microphone)
- `MultiMedia7` -> `DISPLAY_PORT_RX_2` (onboard HDMI)

Installs to `/usr/lib/firmware/updates/qcom/glymur/Lenovo-ThinkPad-T14s-Gen-7-tplg.bin` so it cleanly overrides the 4-FE topology in `linux-firmware-qcom` without pacman file conflicts. Pairs with the `ThinkPadT14sGen7-HiFi.conf` UCM profile in `alsa-ucm-conf` and `linux-omarchy-dtbs` patches `0169`-`0170`.
