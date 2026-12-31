# acer-swift-spin-14-ai-audio

Builds and installs the 4-FE AudioReach topology for the Acer Swift Spin 14 AI
(`SFSP14-Q51T`, Snapdragon X2 Elite / Mahua) under
`/usr/lib/firmware/updates/qcom/glymur/GLYMUR-ACER-Swift-Spin-14-AI-tplg.bin`:

- `MultiMedia1` → `WSA_CODEC_DMA_RX_0` (2× WSA8845 speakers),
  `DISPLAY_PORT_RX_0` and `DISPLAY_PORT_RX_2` (USB-C DisplayPort audio)
- `MultiMedia2` ← `VA_CODEC_DMA_TX_0` (2× internal VA DMICs)
- `MultiMedia3` → `RX_CODEC_DMA_RX_0` (WCD9378 3.5 mm headphones)
- `MultiMedia4` ← `TX_CODEC_DMA_TX_3` (WCD9378 3.5 mm headset microphone)

Installed under `/usr/lib/firmware/updates/` so it overrides any future
`linux-firmware-qcom` file cleanly without pacman file conflicts.
