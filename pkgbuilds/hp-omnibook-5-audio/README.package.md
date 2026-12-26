# hp-omnibook-5-audio

The speaker, headset and microphone topology for the HP OmniBook 5 (14-he0xxx board 8E33 and 16-bf0xxx sharing `x1p42100-hp-omnibook-5.dtb`, Snapdragon X Plus X1P-42-100).

Its device tree, from `linux-omarchy-dtbs`, names the sound card `X1P42100-HP-OMNIBOOK-5`, so the kernel asks for `qcom/x1e80100/X1P42100-HP-OMNIBOOK-5-tplg.bin`. `linux-firmware` does not ship it yet, and without it the sound card fails to instantiate (`-2`) and PipeWire offers only a Dummy Output (omacom/omarchy#23061).

The laptop wires its audio like the ThinkPad T14s: two WSA884x speakers on `WSA_CODEC_DMA_RX_0`, the WCD9385 headset codec on `RX_CODEC_DMA_RX_0` and `TX_CODEC_DMA_TX_3`, two lid DMICs on `VA_CODEC_DMA_TX_0`, and USB-C DisplayPort audio on `DISPLAY_PORT_RX_0` and `DISPLAY_PORT_RX_1`. This package builds Linaro's T14s description under the laptop's card name from `linux-msm/audioreach-topology` and checks the output against the verified `X1E80100-ACER-SWIFT-14-tplg.bin` / `X1E80100-LENOVO-Thinkpad-T14s-tplg.bin` binary tested on an HP OmniBook 5 14-he0xxx (`8E33`).

The file is installed xz-compressed. The kernel tries the plain name, then `.zst`, then `.xz`, so a copy `linux-firmware` ships later is the one it loads, and the two packages never install the same path.

No UCM change is needed here: `alsa-ucm-conf` already ships `HP-OMNIBOOK-5.conf` and `HP-OMNIBOOK-5-HiFi.conf` (omacom/omarchy-pkgs#4538, upstreamed in alsa-project/alsa-ucm-conf#939).

The OmniBook 5 16-bf0xxx shares `x1p42100-hp-omnibook-5.dtb` and the same card name (`X1P42100-HP-OMNIBOOK-5`), so it should load the same topology, though only the 14-he0xxx has been tested on hardware.

## Retirement

Drop this package once `linux-firmware` ships `qcom/x1e80100/X1P42100-HP-OMNIBOOK-5-tplg.bin`.
