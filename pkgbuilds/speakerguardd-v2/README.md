# speakerguardd-v2

speakerguardd 1.0 (`1.0.0alpha.2`), the in-graph speaker protection from
aurora-silicon/speakerguardd. It is a new program, not an upgrade of the 0.1
daemon, so it is packaged under its own name and installs beside the older
daemons: `speakersafetyd`, `speakerguardd` 0.1 (J700) and `speakerguardd-k114`.

## Opt-in: Omarchy keeps both stacks

Omarchy's `aurora-audio` depends on `speakersafetyd` and `speakerguardd`, and
nothing depends on `speakerguardd-v2`, so a default install does not pull it.
Where Aurora ships, v2 is the only speaker stack; here it is a per-Mac opt-in.

Installing it changes no speaker behavior by itself (the microphone unit
below runs on every boot). At every boot exactly one stack holds the
speakers:

- on a kernel with only the legacy interface ("Speaker Volume Unlock"), the
  older daemons;
- on a kernel that serves both interfaces (linux 98cb6a86 and later:
  "Speaker Protection Interface"), the older daemons until
  `aurora-speaker-upgrade` has switched this Mac
  (`/var/lib/aurora-speaker-upgrade/interface` says `v2`); after that v2,
  when the Mac is qualified, and otherwise nothing: the kernel's own limit
  holds the speakers;
- on a v2-only kernel (lab fleet kernels), v2 when qualified, else the
  kernel's floor.

There is no board list: qualification is derived from the Mac's own tuning,
device tree and self-check. `speakerguardd-gate explain` prints v2's decision;
`speakerguardd-legacy-gate` decides the older daemons' (below).

The package conflicts with `omarchy-mac` older than 0.2.14-6: before
omacom/omarchy-mac-pkgs#350, omarchy-mac asked upstream's `legacy` (a
constant no) and left an unswitched Mac's speakers at the kernel's limit.
Update first (`sudo pacman -Syu`), then install.

`aurora-speaker-upgrade` ships disabled: `aurora-speaker-upgrade --check` is a
dry run that writes nothing, and `aurora-speaker-upgrade run` switches the Mac
by hand. Its boot unit, enabled by hand, switches at boot only a speaker whose
protected playback rows are on record. The tool reads the Mac's tuning from
the macOS restore image, fetching ranges from Apple's CDN when it runs.

## The gate on the older daemons

The package adds `60-speakerguardd-v2-gate.conf` to `speakersafetyd.service.d`,
`speakerguardd.service.d` and `speakerguardd-k114.service.d` (the K114 daemon
of omacom/omarchy-pkgs#2719; v2 does not refuse a K114):

```ini
[Service]
ExecCondition=+/usr/lib/speakerguardd-v2/speakerguardd-legacy-gate
```

It is additive: it can only withhold an older daemon's start, never add one.
It waits up to 15 s for the speaker card, before omarchy-mac's own
`wait-for-macaudio` runs, so an older daemon can start up to 15 s later on
a slow boot.
Upstream's gate answers `legacy` with a constant no (speakerguardd 4e690a85)
and stays as upstream ships it; Omarchy's answer is
`speakerguardd-legacy-gate`. omarchy-mac's `speaker-protection-select` runs it
too before it selects "Speaker Volume Unlock" for the older daemons, which a
kernel that carries aurora-silicon/linux#3479 needs.

`speakerguardd-legacy-gate` reads the kernel's interface and the upgrade's
switch with `speakerguardd-gate`'s own `kernel_interface()` and
`upgrade_setting()`, and decides from those alone, never from v2's records of
the moment: provisioning and the silent switch test run after boot, and an
answer that followed them would race them.

| Kernel | Switched to v2 | Older daemons |
|---|---|---|
| No v2 interface | either way | start: v2 cannot run there |
| Both interfaces | no | start |
| Both interfaces | yes | never: v2 protects the speakers, or the kernel's own limit does |
| Only the v2 interface | either way | never: they have nothing to own |
| No speaker card in the wait, or controls that could not be read | no | start, as before this package |
| Same | yes | not without an answer from the kernel |

So a switched Mac has no fallback to the older daemons. When v2 cannot run on
one boot, nothing runs and the kernel's own limit holds the speakers; the
journal of `speakerguardd-v2-provision.service` and
`speakerguardd-v2-selfcheck.service` says why.

## No manual steps, once a Mac is switched

On a gated board, `speakerguardd-v2-provision.service` runs before the
self-check and the supervisor, which both require it:

- it compiles the Mac's tuning bundle (which `aurora-speaker-upgrade` stored)
  into `/var/lib/speakerguardd/params.bin`;
- it binds the blob to the board, kernel, bundle, macOS build and compiler,
  and recompiles when one changes;
- it resolves the seat user by name, never by a fixed uid;
- it writes `/etc/speakerguardd/speakerguardd.conf`.

After the self-check passes, the machine's PipeWire and WirePlumber files are
generated into `/run/speakerguardd-graph`. The user unit
`speakerguardd-v2-graph.service` links them for the seat user only.
`speakerguardd-v2-seat.path` provisions again when another user takes seat0.
Any failure fails closed: the supervisor does not start, and the journal says
why.

Overrides, all optional, go in `/etc/speakerguardd/provision.conf`:
`SGV2_SEAT_USER=<name>` and `SGV2_BUNDLE=<path>`.

Until upstream's `older_stop()` knows `speakerguardd-k114.service`
(aurora-silicon/speakerguardd#460), a switch would leave that daemon holding
the volume lock: the package's `60-speakerguardd-v2-stop-k114.conf` drop-in
stops it, outside the supervisor's sandbox, when the supervisor starts. That
runs after upstream's own `speakerguardd-gate interface`, so on a K114 run
`sudo systemctl stop speakerguardd-k114.service` before
`aurora-speaker-upgrade run`.

## The microphone unit

`speakerguardd-v2-mic.service` is enabled and has no gate, as upstream ships
it (speakerguardd#362): it runs after provisioning and touches no speaker
state. It compiles from the Mac's tuning bundle, which only
`aurora-speaker-upgrade` collects (`--check` stores nothing), so on a Mac that
never ran the tool it removes any graph files it finds and Omarchy's
microphone graph stays; it still writes its refusal record to
`/var/lib/speakerguardd` (and its `/run` state) each boot. After a `run` the
built-in microphone moves to v2's chain as well.

## PipeWire

This package depends on Omarchy's stock `pipewire`. Aurora's recipe depends on
its own build, `pipewire-speaker-graph>=3`. On stock PipeWire a repeated
volume or mute update attenuates a second time on the voicing control, a mute
cuts the graph's input where the voicing control would fade, and PipeWire
does not recover a start the kernel refused. The first two are quieter, never
louder. The hardware rows on omacom/omarchy-pkgs#2560 (J614s, J713) ran stock
PipeWire.

## What it installs

| Path | What |
|---|---|
| `/usr/lib/speakerguardd-v2/` | The supervisor, `speakerguardd-provision`, `speakerguardd-gate`, `speakerguardd-legacy-gate`, `speakerguardd-selfcheck`, `speakerguardd-session` |
| `speakerguardd-v2{,-provision,-selfcheck,-switchtest,-seat,-sleep,-mic}.service`, `speakerguardd-v2-seat.path` | The upstream units, renamed and enabled; each one gated but the microphone's |
| `speakerguardd-v2-session.service`, `speakerguardd-v2-graph.service` (user units) | The session helper, and the seat user's graph links |
| `60-speakerguardd-v2-gate.conf` in `speakersafetyd.service.d`, `speakerguardd.service.d`, `speakerguardd-k114.service.d` | The gate on the older daemons' units (`speakerguardd-legacy-gate`) |
| `60-speakerguardd-v2-stop-k114.conf` in `speakerguardd-v2.service.d` | Stops `speakerguardd-k114.service` when the supervisor starts, until speakerguardd#460 |
| `/usr/lib/lv2/sgv2.lv2/` | The protection unit for the PipeWire filter-chain |
| `/usr/bin/aurora-speaker-tuning` | Reader, validator and compiler for the Mac's own tuning bundle |
| `/usr/share/speakerguardd/` | `gate.json`, `parity.json` and the reference graphs |

## Going back

Upstream removed `aurora-speaker-upgrade --revert` (speakerguardd 4e690a85).

| The Mac | To return to the older daemons |
|---|---|
| Not switched | `pacman -R speakerguardd-v2`: its gate drop-ins go with it and the older daemons run as before |
| Switched | `sudo systemctl stop speakerguardd-v2.service`, `sudo rm /var/lib/aurora-speaker-upgrade/interface`, then reboot: the kernel binds on "Speaker Volume Unlock" and the older daemons take the speakers. Then remove the package (or leave it, unswitched) |

Stop the supervisor first: with the file gone but v2 still running, v2 stays
in charge until it next stops, and the kernel's volume lock returns about 30
seconds after the last v2 owner closes. The switch outlives the package:
removing the package on a switched Mac prints that note (`pre_remove`); with
the file still saying `v2`, a later `speakerguardd-v2` install withholds the
older daemons again. `systemctl stop speakerguardd-v2` alone leaves the
speakers at the kernel's own limit until the next start.

`/var/lib/aurora-speaker-upgrade` (root only), `/var/lib/speakerguardd` and
`/etc/speakerguardd` are left behind for a reinstall; remove them by hand to
start over.

## Source

The pin is the commit aurora-silicon/alarm-aurora pins in its
`speakerguardd-v2` and `aurora-speaker-upgrade` recipes; both packages here
move together. `test.sh` covers Omarchy's gate; upstream's gate is installed
unpatched. `aurora-speaker-tuning` is based on aurora-audio-dsp by saku
(MIT); its notice is installed with the licence.
