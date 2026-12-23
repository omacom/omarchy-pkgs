# hp-omnibook-3-16-ct0-audio

The headphone, speaker and microphone topology and UCM profile for the HP OmniBook 3 16-ct0 (boards 8FD0 and 8FD1, Snapdragon C C1-10-100, which is the SC7280).

Its device tree, from `linux-omarchy-dtbs`, puts the sound card on the qcs6490 machine driver and names it `SC7280-HP-OmniBook-3-16-ct0`, so the kernel asks for `qcom/qcs6490/SC7280-HP-OmniBook-3-16-ct0-tplg.bin`. linux-firmware doesn't have it, and without it the card doesn't register: PipeWire offers only a Dummy Output.

The codec is a WCD937x on the RX and TX SoundWire buses, as on Qualcomm's QCM6490 IDP, the two lid microphones are on `VA_CODEC_DMA_TX_0` and the speakers are an I2S amplifier on the secondary MI2S. This package builds `SC7280-HP-OmniBook-3-16-ct0.m4` with linux-msm/audioreach-topology: Linaro's QCM6490 IDP description with its WSA back end, which the laptop has no use for, replaced by the RB3 Gen 2's secondary MI2S one. Before the change the same build gives linux-firmware's `QCM6490-IDP-tplg.bin` byte for byte, and the recipe checks that too, so a change in `alsatplg` fails the build. Speakers, headphones, jack detection and the internal microphones are tested on a 16-ct0 (board 8FD0).

The file is installed xz-compressed. The kernel tries the plain name, then `.zst`, then `.xz`, so a copy linux-firmware may ship later is the one it loads, and the two packages never install the same path.

The UCM profile is `Qualcomm/qcs6490/SC7280-HP-OmniBook-3-16-ct0.conf` and its HiFi verb, linked from `conf.d/qcs6490/` under the card's DMI long names (`HP-HPOmniBook3LaptopAI16_ct0xxx-8FD0` and the other product and board). It uses alsa-ucm-conf's shared card, WCD937x and RX macro files and changes nothing in that package.

Nothing protects the speakers, so the profile holds the stream volume at unity gain. The headset microphone records silence and has no UCM device.

## Retirement

Drop the topology once linux-firmware ships an OmniBook 3 16-ct0 one, and the UCM files once alsa-ucm-conf has a profile for the laptop: the same paths in both packages would conflict.
