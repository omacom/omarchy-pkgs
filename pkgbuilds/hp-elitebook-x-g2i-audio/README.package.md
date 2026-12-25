# HP EliteBook X G2i audio

Speakers and microphone for the HP EliteBook X G2i and X Flip G2i (Panther
Lake, board 8E86): RT712 SDCA codec plus four TAS2783 smart amps over
SoundWire.

**Without this package and the kernel it depends on, the machine has no Speaker
device at all** — not quiet, absent. `pactl list cards` shows the card stuck on
profile `off` with no usable sink.

## Where the fix actually lives

Most of the fix is kernel-side, and every piece is an edit to a file that
already exists in the kernel. They ship as patches in `linux-omarchy`, the
Omarchy default kernel:

| Patch | What it does |
|---|---|
| `0532-asoc-ptl-match-hp-elitebook-x-g2i` | Adds the match-table entry for the board's RT712 (link 3) + quad TAS2783A (link 2). Without it SOF falls back to a barebones machine driver and never instantiates the amps. The array lists the amps L,R,L,R by physical side, which is load-bearing for stereo. |
| `0533-soundwire-stream-second-dai-ports` | Stops a second DAI joining a stream from overwriting the first DAI's port config. Not board-specific. |
| `0536-sof-sdw-four-amp-two-pdis` | Gives the amp dai_link two CPU pins, which selects the `sdca-2amp` topology. |

On a BIOS that describes the amps (01.02.02), each amp keeps the whole
two-channel port and takes its own side, as its firmware image selects. The
Omarchy kernel series has that guard in `0516-asoc-fixes-7`. On a BIOS that
does not describe the amps (01.01.18), the driver gives each amp one channel
itself; that is upstream since 7.3 (`173cb3147ba2`). The card
reports `spk:tas2783` (the TAS2783A component name) from 7.2 on. The remaining
tas2783 patches in `linux-omarchy` (`0534`, `0535`, `0537`-`0539`, `0541`)
cover resume, the factory calibration and the volume controls, and are
described in their own headers.

The patches in the table are what make the machine stereo. Without them all
four amplifiers receive the same channel and the speakers play mono-left — a
state in which every check short of listening reports a healthy stereo card.

Neither belongs in DKMS. A DKMS module that rebuilds `snd-soc-acpi-intel-match`
has to carry a frozen copy of every Intel platform's match table, which silently
reverts upstream fixes for unrelated machines and stops compiling the first time
ASoC changes a struct — with no speakers and no warning as the failure mode.

## What this package installs

### 1. The Speaker device

`sof-soundwire/HiFi.conf` includes `/sof-soundwire/${SpeakerCodecFile}.conf`
with no whitelist. With the kernel reporting `spk:tas2783`, stock
`alsa-ucm-conf` resolves that to `tas2783.conf`. Release 1.2.16.1 does not have
that file, and the whole card then fails to load: no speakers, no headphones,
no microphone. Later releases will have it, so this package cannot own that
path.

The package ships the Speaker device as
`sof-soundwire/tas2783-hp-elitebook-x-g2i.conf` and a card override that points
`SpeakerCodecFile` at it. UCM reads `conf.d/sof-soundwire/<card long name>.conf`
before the driver-wide file, so the override is installed under both card names
of board 8E86:

- `HP-HPEliteBookXG2i14inchNotebookNextGenAIPC-SBKPFV3-8E86` (X G2i)
- `HP-HPEliteBookXFlipG2i14inchNotebookNextGenAIPC-SBKPFV3-8E86` (X Flip G2i)

Nothing `alsa-ucm-conf` owns is modified or overwritten.

The device also pins the four per-amp digital trims to −12 dB. They default to
hardware maximum and are not reachable from PipeWire's volume control, which
sits on a separate downstream stage.

### 2. Firmware filename links

`tas2783-sdw.c` requests `8E86-2-{9,A,C,D}.bin`. `linux-firmware` ships the same
per-amp calibration blobs as `8E86-2-0x{9,A,C,D}.bin.zst`. A naming bug, not
missing firmware — so the package symlinks rather than copies, leaving
`linux-firmware` owning the real files. The install script writes each link it
makes to `/var/lib/hp-elitebook-x-g2i-audio/created-links`. `post_remove`
removes only the links in that list, and only while each is still a link to the
`0x` name. A name that existed before the install is not replaced and not
removed. Links from a release before 1.1.0-16 are in no list that this release
reads, and nothing tells them from a link that was there before the package.
They stay when the package is removed.

There is no safe command that removes all four names. One of them can be a
regular file, or a link that was there before the package. Look at each name
first:

    ls -l /usr/lib/firmware/8E86-2-{9,A,C,D}.bin.zst

Remove a name only when it is a link to the `0x` name beside it and you know
this package made it.

### 3. Boot-race protection, two layers

The amps download firmware asynchronously at boot. If WirePlumber enumerates the
card first, the Speaker device is skipped and the whole HiFi profile comes up
unavailable — no sinks, no sources — on a random subset of boots.

`wait-tas2783-controls` runs as WirePlumber's `ExecStartPre` and waits for
every amp to settle. The wait has two limits: the script stops at 19 s on its
own clock, and `timeout 20s` in the drop-in ends it at 20 s even when an
`amixer` call hangs. It does not wait on a kcontrol appearing and
a fixed sleep: all four controls are created when the components probe, but
each amp then applies its factory calibration in turn, about a second apart,
and an amp is not ready until its own pass is done. While one is still
initialising its register cache is synced over anything written, so the wait
writes the trim the UCM sequence will write anyway and requires all four amps
to hold it on two consecutive passes. It returns in about a second on a settled
card and never blocks login.

That narrows the window without closing it, so
`hp-elitebook-x-g2i-audio-recover.service` runs once per session afterwards and
checks three faults. The last two are the reason it exists, because both look
healthy from above:

- the card can sit on a perfectly healthy `HiFi` profile while the PipeWire
  graph does not reach the speakers, so a profile-only check reports success on
  a silent machine;
- the UCM Speaker sequence can be abandoned part-way, leaving the output
  switches off and the per-amp trim at hardware maximum, while the profile is
  `HiFi`, the graph is fully linked and every level reads plausible. Observed
  on 7.2.8-11: kcontrols at 9.6 s, calibration finishing at 10.8, 11.9, 13.0
  and 14.0 s, and WirePlumber enumerating at 13.6 s. The repair is gated on the
  `Headphone Jack` kcontrol, because with headphones plugged in UCM switches
  the Speaker device off on purpose and the controls read exactly the same.

It logs a graph snapshot on every run, healthy or not, and only restarts the
shell when it actually repaired something.

## Upstream status

The interim, in the same spirit as `dell-xps-touchpad-haptics`. Each of these
retires a layer when it lands:

| Piece | Real home | Status |
|---|---|---|
| Match-table entry | Linux, `soc-acpi-intel-ptl-match.c` | ported to the sound tree, not posted |
| TAS2783A component name | Linux, `sound/soc/sdw_utils/soc_sdw_utils.c` | merged, `79bec4638` |
| Second-DAI port overwrite | Linux, `drivers/soundwire/stream.c` | ported, not posted; a general bug |
| Two-PDI amp split | Linux, `sof_sdw.c` | ported, not posted |
| Whole port for a described amp | Linux, `tas2783-sdw.c` | upstream in another form for 7.4 (`5310547c148b`, `29993a4d8c8d`); in `linux-omarchy` through `0516-asoc-fixes-7` |
| Firmware naming | `linux-firmware` / `tas2783-sdw.c` | reworked in the sound tree for 7.5 (`9d28c97118`) |
| Speaker device definition | `alsa-ucm-conf` | generic `tas2783.conf` merged (`182d0122`), not in a release |

## Scope

This package carries **enablement only** — it makes the hardware work, and
contains no vendor-derived tuning data. The perceptual voicing (HP's factory
DTS:X Ultra curve) ships separately as an Omarchy audio tuning, matched on the
board, and is an independent decision.

## Verifying

```bash
amixer -c 0 info | grep Components            # expect " spk:tas2783"
pactl list cards | grep 'Active Profile'      # expect HiFi
journalctl -k -b | grep -o 'sof-sdca-.amp'    # expect sdca-2amp, NOT sdca-1amp
speaker-test -c 2 -t pink                     # left must come from the left
wpctl status                                  # expect a Speaker sink and a Mic source
journalctl --user -u hp-elitebook-x-g2i-audio-recover -b
```

`sdca-1amp` means the two-PDI split did not take effect and the machine is
playing mono out of all four speakers. That is a kernel-patch problem, not a
tuning problem — do not go looking at levels.

A reboot is required after install: the kernel side of the fix cannot apply to
the running kernel.
