# asus-zenbook-a14-ux3407na-audio

The AudioReach topology for the ASUS Zenbook A14 UX3407NA (Snapdragon X2, Glymur) with WCD9378 ("Tambora") headphone jack playback, headset microphone capture, and DisplayPort audio (`DISPLAY_PORT_RX_0`/`1`/`2`) enabled.

`linux-firmware-qcom` ships `qcom/glymur/GLYMUR-ASUS-Zenbook-A14-UX3407NA-tplg.bin` with only `MultiMedia1` (speakers on `WSA_CODEC_DMA_RX_0`) and `MultiMedia2` (internal DMICs on `VA_CODEC_DMA_TX_0`). This package builds an updated topology from `linux-msm/audioreach-topology` adding `MultiMedia3` (`RX_CODEC_DMA_RX_0`, WCD9378 headphones), `MultiMedia4` (`TX_CODEC_DMA_TX_3`, WCD9378 headset mic), and `MultiMedia5`/`6`/`7` (`DISPLAY_PORT_RX_0`/`1`/`2`).

The topology is installed under `/usr/lib/firmware/updates/qcom/glymur/` so it overrides `linux-firmware-qcom`'s speakers-only file cleanly without any package ownership conflict.

The matching UCM profile (`Qualcomm/glymur/ZenbookA14-HiFi.conf`) is carried in `alsa-ucm-conf`, and the WCD9378 SoundWire/SDCA and DisplayPort audio device tree links live in `linux-omarchy-dtbs`.

## Retirement

Drop this package once `linux-msm/audioreach-topology` and `linux-firmware-qcom` ship the updated `GLYMUR-ASUS-Zenbook-A14-UX3407NA-tplg.bin` with `RX_CODEC_DMA_RX_0`, `TX_CODEC_DMA_TX_3`, and `DISPLAY_PORT_RX_{0,1,2}`.
