# huawei-vghh-audio

Speakers for the Huawei VGHH-XX (board `VGHH-XX-PCB`, version `M1010`, Core
Ultra 7 155H / Meteor Lake).

On stock Linux the four speakers play as one quiet, thin stereo pair and the
volume control only moves some of them. This package sets up the amplifiers
the way the laptop's own Windows driver does, gives the woofers and tweeters
their own channels, and runs the card in Pro Audio mode. Omarchy's speaker
tuning for this laptop (`default/audio/tunings/huawei-vghh/`) sits in front of
the result and does the woofer/tweeter crossover.

> **For this board only.** The amplifier register values were measured on a
> VGHH-XX and are only written there: `amp-init` and the session check both
> check DMI first and do nothing anywhere else. The modprobe option has no
> such check, so do not install this package on other hardware.

## The hardware

- Codec: Conexant CX11970, subsystem `19e5:32a4`, behind the SOF HDA DSP
  (`sof-hda-dsp`, card id `sofhdadsp`). Its labels are swapped: output `0x23`
  → pin `0x26` = ALSA "Speaker" drives the **woofers**, output `0x22` → pin
  `0x1d` = ALSA "Bass Speaker" drives the **tweeters**.
- Amplifiers: three FS2119 chips (ID register `0x03` = `0x2019`). ACPI
  `HWSP0001:00` holds the tweeter amplifier at `0x69`, and `HWSP0001:01` holds
  the two woofer amplifiers at `0x6b` and `0x69`.

## What each file does

- `/usr/lib/firmware/intel/sof-ipc4-tplg/huawei-vghh-quad.tplg`: SOF v2.14's
  `sof-hda-generic` topology with the analog playback path replaced by a
  four-channel host→link copier pair (woofers on channels 1-2, tweeters on
  3-4), **plus a four-channel input format on the analog capture link copier**.
  Without that second change the kernel programs the playback link with two
  channels, because it takes the link's channel count from the capture copier
  of the same link, and audio plays at half speed. `build()` compiles it from
  the pinned SOF commit and `huawei-vghh-quad.patch`, and checks both the
  source and the result by sha256 (alsatplg 1.2.16 reproduces it byte for
  byte).
- `/usr/lib/modprobe.d/huawei-vghh-audio.conf`: selects that topology.
- `/usr/lib/huawei-vghh-audio/amp-init` and `huawei-vghh-amp.service`: write
  the volume, registers `0x15`/`0x41` and the coefficient/routing table that
  the Windows driver loads at playback start, at boot and after every resume.
  The script mutes each chip before writing, reads the values back, and never
  writes to a chip whose ID or run state is unexpected. One failing chip does
  not stop the others. `amp-init --status` prints the current registers;
  `--dry-run` writes nothing. The unit is enabled by the package's own
  `*.wants` links, so it also works in a chroot install.
- `/usr/lib/modules-load.d/huawei-vghh-audio.conf`: loads `i2c-dev` for
  `amp-init`.
- WirePlumber rules (`60-huawei-vghh-*.conf`), all matched on the card's long
  name `HUAWEI-VGHH_XX-M1010-VGHH_XX_PCB`:
  - `soft-volume`: software volume, so both speaker pairs follow the slider.
    The hardware volume only moves "Speaker".
  - `pro-audio`: pins the Pro Audio profile, where the four-channel output
    exists, and names the HDMI outputs and microphones.
  - `keepalive`: keeps the speaker output running between sounds, so playback
    starting and stopping does not pop.
- `/usr/lib/huawei-vghh-audio/speakers-session` and the
  `huawei-vghh-speakers.service` user unit: run with every user's WirePlumber.
  They turn the codec's speaker switches on (nothing else does in Pro Audio,
  and they reset whenever WirePlumber restarts), then check:
  - four channels
  - a playback rate of about 48000 frames per second
  - that the amplifier service succeeded
  - that an installed Omarchy speaker tuning is actually running

  If any check fails, they show a notification.

## The raw speaker output

The Pro Audio output `…pro-output-0` sends full-range sound at full level to
all four speakers, bass into the tweeters included. Omarchy hides it while its
speaker tuning runs. It is visible, labelled "Raw speakers (unfiltered - do
not use)", whenever the tuning is not running:

- after `omarchy audio tuning off`
- between the reboot after installing this package and the migration's next run
- while EasyEffects is active
- if the tuning service fails

`omarchy audio tuning off` makes the raw output the default on purpose: that is
what switching the tuning off asks for, so the speakers then play unfiltered.
Keep the volume low in that state.

In the other three states nothing selects the raw output. It ranks lowest on
purpose, and in Pro Audio mode the three HDMI / DisplayPort outputs exist even
with nothing plugged in, so sound goes to "HDMI / DisplayPort 1" and the laptop
is silent. That is the intended, safe failure: the speakers never get
unfiltered full-range sound unless someone asks for it. To get sound back, run
`omarchy audio tuning on`.

## Safety

Linux has no speaker protection for this laptop like the Windows driver has.
The amplifier values match Windows, and Omarchy's tuning ends in a limiter at
−1 dBFS. Even so, avoid long sessions at 100 % volume. The amplifier
supply-voltage setting that Windows changes is never read or written.

## Tested

One unit: BIOS 1.31, kernel 7.3.6, PipeWire 1.6.12, WirePlumber 0.5.19,
sof-firmware 2026.09.2, alsa-utils 1.2.16.

## Removing it

`pacman -R huawei-vghh-audio`, run `omarchy audio tuning off`, then reboot.
The card comes back in its stock stereo HiFi profile and the amplifiers in
their firmware state.

## Retirement

- Topology and modprobe option: drop once SOF ships a four-channel HDA
  topology this board selects by itself.
- `amp-init` and its unit: drop once a kernel driver configures `HWSP0001`
  amplifiers.
- `speakers-session`: drop once UCM or WirePlumber turns the speaker switches
  on in Pro Audio mode, and the topology is in SOF (nothing left to check).
- WirePlumber rules: drop with the topology. Without the four-channel output
  the card needs neither Pro Audio nor software volume.
