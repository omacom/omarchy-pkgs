# lenovo-yoga-slim-7-14q8y11-audio

Speakers and microphones AudioReach topology for the Lenovo Yoga Slim 7 14Q8Y11 (machine type `83QR`, Snapdragon X2 Plus / Kalambo, `lenovo,yoga-slim7x-gen11-kalambo`) and Lenovo Yoga Slim 7x Gen 11 (Snapdragon X2 Elite / Glymur, `lenovo,yoga-slim7x-gen11`).

Both device trees (`kalambo-lenovo-yoga-slim7x.dts` and `glymur-lenovo-yoga-slim7x.dts`) name the sound card `GLYMUR-LENOVO-Yoga-Slim7x`. Because `linux-firmware-qcom` does not yet ship a board-named topology under that name, `qcom-apm` fails to load firmware and the sound card does not register:

```
qcom-apm gprsvc:service:2:1: Direct firmware load for qcom/glymur/GLYMUR-LENOVO-Yoga-Slim7x-tplg.bin failed with error -2
qcom-apm gprsvc:service:2:1: tplg firmware loading qcom/glymur/GLYMUR-LENOVO-Yoga-Slim7x-tplg.bin failed -2
snd-x1e80100 sound: ASoC: failed to instantiate card -2
```

Both boards wire the same two audio DAI links as Qualcomm's Glymur CRD:
- Four WSA8845 amplifiers (`WooferLeft`, `TweeterLeft` on `swr0`; `WooferRight`, `TweeterRight` on `swr3`) on `WSA_CODEC_DMA_RX_0` (`MultiMedia1 Playback`)
- Four DMICs (`VA DMIC0`–`VA DMIC3`) on `VA_CODEC_DMA_TX_0` (`MultiMedia2 Capture`)

`alsa-ucm-conf` already matches `LENOVO.*(Yoga Slim 7).*` in `Qualcomm/glymur/glymur.conf` and loads `LENOVO-Slim-7x.conf` / `Slim7x-HiFi.conf`, exposing the four-channel `Speaker` sink and internal `Mic` source once the topology is present.

## What this package installs

- `/usr/lib/firmware/qcom/glymur/GLYMUR-LENOVO-Yoga-Slim7x-tplg.bin.xz`: compressed copy of `linux-firmware-qcom`'s `GLYMUR-CRD-tplg.bin` (SHA-256 `ea851335b7e8e13977a597250f2c0f1b6434d68f2248ae85a332e158fd64db57`). Because the kernel tries plain `.bin`, then `.zst`, then `.xz`, once `linux-firmware-qcom` ships the board-named topology its copy takes precedence with no pacman file conflict.

## Retirement

Drop this package once `linux-firmware-qcom` ships `qcom/glymur/GLYMUR-LENOVO-Yoga-Slim7x-tplg.bin`.
