# asus-zenbook-a16-audio

Audio for the ASUS Zenbook A16 (UX3607OA, Snapdragon X2 Elite / Glymur).

Before linux-firmware carried the board's topology, the `snd-x1e80100` card failed to probe:

```
qcom-apm gprsvc:service:2:1: tplg firmware loading qcom/glymur/GLYMUR-ASUS-Zenbook-A16-UX3607OA-tplg.bin failed -2
snd-x1e80100 sound: ASoC: failed to instantiate card -2
```

so there is no ALSA card and PipeWire only offers a dummy output.

The board has four WSA884x speakers on `WSA_CODEC_DMA_RX_0`, two DMICs on `VA_CODEC_DMA_TX_0`, a WCD9378 headset codec, and three DisplayPort outputs (`mdss_dp0`/`mdss_dp1` on the USB-C ports, `mdss_dp2` behind the PS185HDM bridge for onboard HDMI).

- The topology, `qcom/glymur/GLYMUR-ASUS-Zenbook-A16-UX3607OA-tplg.bin`, is built from `linux-msm/audioreach-topology` `592149f1` (the A16's dedicated front ends, `31eaaac0`) and installed under `/usr/lib/firmware/updates`, so it overrides linux-firmware-qcom's CRD copy without a file conflict. Its PCM layout is `hw:,0` speakers, `hw:,1` DMICs, `hw:,2/3/6` DisplayPort, `hw:,4` headphones, `hw:,5` headset mic. `MultiMedia1` (speakers) and `MultiMedia2` (DMICs) advertise `S24_LE,S16_LE` (matching the formats `q6apm-dai` accepts) so ALSA front-end negotiation opens `S24_LE` on `pcm0p` and `pcm1c` instead of truncating software-attenuated speaker output and DMIC capture to 16 bits; `MultiMedia5` (headphones) stays `S16_LE` because the WCD9378 SDCA `IT 41` endpoint rejects `48000Hz, 24bits` with `-EINVAL`.
- `/usr/share/alsa/ucm2/glymur/GLYMUR-ASUS-Zenbook-A16-UX3607OA-HiFi.conf` defines Speaker, Microphone, Headphones, Headset and HDMI0/1/2. Every optional device is behind a `ControlExists` guard, so a kernel without the DisplayPort links or a topology without the front ends keeps Speaker and Microphone working instead of failing the whole HiFi profile under ACP. The three DisplayPort routes are enabled in the verb so ACP can open the DP PCMs with nothing plugged; forcing playback to an unplugged output still times out (`-110`) and wedges the card.
- `/usr/share/alsa/ucm2/conf.d/glymur/ASUSTeKCOMPUTERINC.-ZenbookA16UX3607OA-1.0-UX3607OA.conf` points the card at that profile and adds a `FixedBootSequence` that sets the four WSA digital volumes to `100%`, the kernel's ceiling, on every boot: 84 (0 dB) with linux-omarchy-aarch64's Zenbook A16 limit, 81 (-3 dB) on a kernel without it. The CRD profile sets them only in a `BootSequence`, which runs when the card has no saved state, so a level saved under the kernel's earlier -3 dB ceiling would otherwise stick, and with software volume nothing else moves them.

The kernel requests the topology by the device tree's model, while UCM looks the profile up by the card's long name, which the kernel builds from DMI (`board_vendor-product_name-product_version-board_name`, stripped of spaces).

## DisplayPort

DisplayPort playback also needs the DT links from `linux-omarchy-dtbs` 7.3-111 (patch `0109`): `mdss_dp0/1/2` to `DISPLAY_PORT_RX_0/1/2`. Without them the card has no DP PCMs, the `DPn Jack` controls do not exist, and the guarded HDMI devices stay out of the profile.

The three DP routes are enabled in `SectionVerb`, not only in the HDMI devices. ACP probes the DP PCMs even with nothing plugged; without the route that open fails with `no backend DAIs enabled` (`-EINVAL`), and one unopenable PCM rejects the whole HiFi profile. The `ControlExists` guards cannot prevent that, because the `DPn Jack` controls exist as soon as the DT links do. Only the WCD routes stay device-only. Forcing playback to an unplugged DP output still times out (`-110`) and wedges the card. The Headset device uses `JackControl "Mic Jack"` and `JackHWMute "Mic"`, as the A14 profile does: linux-omarchy's WCD9378 MBHC detection (patch `3071`, from `7.3.8-5`) measures the plug impedance, so `Mic Jack` is only reported for a TRRS headset and plain TRS headphones keep the built-in `Mic`. The package therefore requires `linux-omarchy>=7.3.8-5`.

## Suspend

With an HDMI sink as the default, WirePlumber's 5 s `session.suspend-timeout-seconds` outlives the sleep hook's 4 s SoundWire wait, so the HDMI PCM is still open when `msm_dp` tears the link down and its audio component times out. `60-asus-zenbook-a16-node-names.conf` gives the five playback nodes `session.suspend-timeout-seconds = 2`, so they suspend inside the hook; playback then resumes on the HDMI sink. Found and tested by fiplox.

## SoundWire clock stop

The four amplifiers sit on two SoundWire buses, the left pair on `6c80000.soundwire` and the right pair on `6ca0000.soundwire`. Both controllers runtime-suspend 3 s after the speakers go idle by stopping the bus clock, and resume by restarting it. On this board that resume leaves one bus's amplifiers unattached, or attached with every register reading `0x21`, about two times in three (10 of 15 idle/play cycles). The amplifier driver's PA recovery then reports `PA fault ... 0x21` and leaves that pair disabled, so half the speakers are silent until the next stop. A full controller reset and enumeration, as at boot, has always brought all four up.

`60-asus-zenbook-a16-soundwire.rules` sets `power/control=on` on the two controllers, for this board only (DMI board `UX3607OA`), so the bus clock never stops. With it all four amplifiers stayed attached through every idle/play cycle, and idle battery draw rose by under 0.1 W (6.52 W to 6.61 W, averaged over 40 s windows).

## Volume

UCM merges the four amplifiers' `PA Volume` controls into one `Speakers Volume`, which PipeWire uses as the speakers' hardware volume and fills out with software attenuation below it. On this board `PA Volume` does not change the output: measured with the built-in microphones, a woofer gave the same level (within 0.1 dB) at PA 6 and 12, with the amplifier's compander on and off, on fresh streams and at -20 and -1 dBFS, although the register write reaches the amplifier. So the part of the volume range the PA covers did nothing, about the top 30% with the upstream 0 dB PA ceiling.

`60-asus-zenbook-a16-soft-volume.conf` is a WirePlumber rule that sets `api.alsa.soft-mixer` for this card (matched on its long name), so PipeWire does all of the volume in software and leaves the amplifiers at the levels UCM sets.

## Retirement

- Topology: drop once linux-firmware-qcom ships an A16 topology that includes `31eaaac0` plus `S24_LE,S16_LE` on `MultiMedia1`/`MultiMedia2` while keeping `MultiMedia5` at `S16_LE`; the packaged file then takes over.
- UCM profile: drop once alsa-ucm-conf's Zenbook A16 profile matches this one (DP/headphone/headset devices with the guards and the WSA `FixedBootSequence`).
- udev rule: drop once the Qualcomm SoundWire driver resumes v3.1.0 controllers reliably, for example by resetting and re-enumerating instead of exiting clock stop.
- WirePlumber rules: drop once the shell names come from UCM and `PA Volume` changes the output on this board.
