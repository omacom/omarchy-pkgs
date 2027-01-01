# acer-aspire-14-ai-audio

The speaker and microphone topology for the Acer Aspire 14 AI (A14-11M, Snapdragon X X1-26-100, board `Tiguan_SX1`).

Its device tree, from `linux-omarchy-dtbs`, names the sound card `X1P42100-ACER-Aspire-14-AI`, so the kernel asks for `qcom/x1e80100/X1P42100-ACER-Aspire-14-AI-tplg.bin`. linux-firmware doesn't have it, and without it the card doesn't register.

The laptop wires its audio identically to the Acer Aspire 16 AI (`Venue_SX1`) and ThinkPad T14s: two WSA8845 speakers on `WSA_CODEC_DMA_RX_0`, the WCD9385 headset codec on the RX and TX codec DMA ports, two lid microphones on `VA_CODEC_DMA_TX_0`, and DisplayPort audio on the three DisplayPort ports. This package builds Linaro's T14s description under the laptop's name, from `linux-msm/audioreach-topology`, and verifies the output SHA-256 against the tested topology (`aa303397...`).

The file is installed xz-compressed. The kernel tries the plain name, then `.zst`, then `.xz`, so a copy linux-firmware may ship later is the one it loads, and the two packages never install the same path.

The UCM profile is in this repository's `alsa-ucm-conf`, matched by the laptop's DMI (`SX1-Aspire 16 AI-Tiguan_SX1`).

## Retirement

Drop this package once linux-firmware ships an Aspire 14 AI topology.
