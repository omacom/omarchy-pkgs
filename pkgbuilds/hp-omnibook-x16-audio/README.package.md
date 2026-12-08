# hp-omnibook-x16-audio

Speakers, internal microphones, and WCD9378 ("Tambora") 3.5 mm combo jack (stereo headphones and TRRS headset microphone) support for HP board `8F46` Snapdragon X2 laptops: the HP OmniBook X 14 (`14-kr1xxx`, Kalambo / Mahua) and HP OmniBook X 16 (`16-cp1xxx`, Mahua).

Without a board-named AudioReach topology, `qcom-apm` fails to load firmware and the sound card does not register:

```
qcom-apm gprsvc:service:2:1: tplg firmware loading qcom/glymur/HP-OmniBook-X16-tplg.bin failed -2
snd-x1e80100 sound: ASoC: failed to instantiate card -2
```

Both device trees (`kalambo-hp-omnibook-x-8f46.dtsi` and `mahua-hp-omnibook-x16.dts`) name the sound card `HP-OmniBook-X16` and wire the same audio layout as the ASUS Zenbook A14 UX3407NA:
- Two WSA8845 speaker amplifiers (`SpkrLeft`, `SpkrRight` on `swr0`) on `WSA_CODEC_DMA_RX_0` (`MultiMedia1 Playback`)
- Two internal digital microphones (`VA DMIC0`, `VA DMIC1`) on `VA_CODEC_DMA_TX_0` (`MultiMedia2 Capture`)
- Qualcomm WCD9378 ("Tambora") SDCA combo jack codec (`0217:0110` on `swr2`/`swr1`) on `RX_CODEC_DMA_RX_0` (`MultiMedia3 Playback`, stereo headphones) and `TX_CODEC_DMA_TX_3` (`MultiMedia4 Capture`, TRRS headset mic)

## What this package installs

- `/usr/lib/firmware/qcom/glymur/HP-OmniBook-X16-tplg.bin.xz`: 4-FE AudioReach topology compiled from `linux-msm/audioreach-topology` (`592149f12d1606ba905f4a70dfa4d436c3aac160`, SHA-256 `298e93b7a40751f5aec303507eec7fff17d86709b61b85a1ad961afc42a8f310`). Compressed with `xz -C crc32` so upstream `linux-firmware-qcom` takes precedence automatically with no file conflict once it ships `HP-OmniBook-X16-tplg.bin`.
- `/usr/share/alsa/ucm2/Qualcomm/glymur/HP-OmniBook-X16.conf` and `HP-OmniBook-X16-HiFi.conf`, symlinked into `/usr/share/alsa/ucm2/conf.d/glymur/` by DMI card long name. The `Headphones` and `Headset` sections are guarded by `ControlExists` so speakers and internal microphones continue working cleanly even on device trees without the WCD9378 nodes.

## Retirement

- Topology `.bin.xz`: drop once `linux-firmware-qcom` ships a 4-FE `qcom/glymur/HP-OmniBook-X16-tplg.bin`.
- UCM profile: drop once `alsa-ucm-conf` matches `HP.*HP OmniBook X.*8F46` in `Qualcomm/glymur/glymur.conf` with WCD9378 headphones/headset support and WSA digital volume boot initialization.
