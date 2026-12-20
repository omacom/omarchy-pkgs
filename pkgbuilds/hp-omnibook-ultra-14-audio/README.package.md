# hp-omnibook-ultra-14-audio

Speakers and microphones for the HP OmniBook Ultra Laptop 14-kg0xxx (board `8F03`, Snapdragon X2 Elite / Glymur).

Without a board-named AudioReach topology, `qcom-apm` fails to load firmware and the sound card does not register:

```
qcom-apm gprsvc:service:2:1: tplg firmware loading qcom/glymur/GLYMUR-HP-OmniBook-Ultra-14-kg0xxx-tplg.bin failed -2
snd-x1e80100 sound: ASoC: failed to instantiate card -2
```

The board's device tree (`glymur-hp-omnibook-ultra-kg0xxx.dts`) wires the exact same two audio links as Qualcomm's Glymur CRD:
- Four WSA8845 amplifiers (`WooferLeft`, `TweeterLeft` on `swr0`; `WooferRight`, `TweeterRight` on `swr3`) on `WSA_CODEC_DMA_RX_0` (`MultiMedia1 Playback`)
- Two DMICs (`VA DMIC0`, `VA DMIC1`) on `VA_CODEC_DMA_TX_0` (`MultiMedia2 Capture`)

## What this package installs

- `/usr/lib/firmware/qcom/glymur/GLYMUR-HP-OmniBook-Ultra-14-kg0xxx-tplg.bin.xz`: compressed copy of `linux-firmware-qcom`'s `GLYMUR-CRD-tplg.bin` (SHA-256 `ea851335b7e8e13977a597250f2c0f1b6434d68f2248ae85a332e158fd64db57`). Because the kernel tries plain `.bin`, then `.zst`, then `.xz`, once `linux-firmware-qcom` ships the board-named topology its copy takes precedence with no pacman file conflict.
- `/usr/share/alsa/ucm2/conf.d/glymur/HP-HPOmniBookUltraLaptop14_kg0xxx-ConfigID-8F03.conf`: Qualcomm Glymur four-speaker + DMIC UCM profile (`Qualcomm/glymur/HiFi.conf`) with a `FixedBootSequence` setting the four WSA digital volumes to `100%` (the kernel's `-3 dB` ceiling, `81`).

## Notes

- **SoundWire runtime PM:** Kernel patch `2438` (`soundwire: qcom: re-enumerate v3.1.0 controllers on runtime resume`) handles both WSA SoundWire buses (`6c80000.soundwire`, `6ca0000.soundwire`) cleanly across idle/resume cycles without needing a udev keep-awake rule.
- **Volume control:** Like the ASUS Zenbook A16, WSA8845 `PA Volume` does not attenuate playback on this board. Software volume (`api.alsa.soft-mixer = true`) works if full-range volume scaling is desired, though with the `-3 dB` digital ceiling, 50% cubic volume drops playback ~6-7 dB relative to hardware mixer mode.
- **Headphone jack:** The 3.5 mm jack uses a Qualcomm SoundWire SDCA codec (`0217:0110`, ACPI `\_SB.ADSP.ADCM.ASCD.QSJ0.SJ01`) which has no Linux kernel driver yet and is not part of this package.

## Retirement

- Topology `.bin.xz`: drop once `linux-firmware-qcom` ships `qcom/glymur/GLYMUR-HP-OmniBook-Ultra-14-kg0xxx-tplg.bin`.
- UCM profile: drop once `alsa-ucm-conf` matches `HP.*HP OmniBook Ultra.*8F03` in `Qualcomm/glymur/glymur.conf` and initializes WSA digital volumes on boot.
