# speakerguardd-v2

speakerguardd 1.0 (`1.0.0alpha.2`), the in-graph speaker protection from
aurora-silicon/speakerguardd. It is a new program, not an upgrade of the 0.1
daemon, so it is packaged under its own name and installs beside the older
daemons: `speakersafetyd`, `speakerguardd` 0.1 (`j700` Neo), and
`speakerguardd-k114`.

## Default-on for cleared silent Macs, with gates and persistent off file

`omarchy-mac` pulls in `speakerguardd-v2`, `aurora-speaker-upgrade`, and
`lzfse` so Macs Aurora has cleared in `gate.json` (`playback_rows`) get
speakers automatically on fresh installs and on `omarchy update`.

Omarchy keeps both stacks separated:
- Macs on the 24 `speakersafetyd` profiles (numeric `[Globals] visense_pcm`)
  and MacBook Neo (`j700`) stay on their current speaker and microphone stacks
  (enforced by `aurora-speaker-upgrade`'s `omarchy-boot-gate` and
  `speakerguardd-v2-mic.service`'s `omarchy-mic-gate`).
- On cleared v2 speaker boards whose built-in microphone is already owned by
  `aurora-audio` (`99-asahi.conf`, e.g. `j704`, `j713`, `j714`), both
  `omarchy-mic-gate` and `speakerguardd-provision`'s `mic_step()` leave the
  `asahi-audio` microphone graph untouched so v2 never fights
  `omarchy-audio-asahi-mic-map`.
- All `speakerguardd-v2` system and user units (including
  `speakerguardd-v2-mic.service` and `speakerguardd-v2-ready.service`, but
  excluding `speakerguardd-v2-sleep.service` so an already-running v2 still
  cleans up speaker PCMs if the Mac suspends before reboot) carry
  `50-omarchy-speaker-v2-off.conf`
  (`ConditionPathExists=!/etc/omarchy-mac/no-speakerguardd-v2`). Creating that
  file survives updates and restarts and disables all v2 units.
- Upstream's three `50-speakerguardd-rt.conf` real-time scheduling drop-ins
  (`user@.service`, `pipewire.service`, `wireplumber.service`) are shipped as
  templates under `/usr/share/speakerguardd/systemd/` and emitted into `/run`
  by `speakerguardd-v2-rt-generator` **only** on Macs switched to v2
  (`/var/lib/aurora-speaker-upgrade/interface == "v2"`) when the off file is
  absent. Unswitched M1–M4 and `j700` Neo Macs get no RT drop-in changes. On a
  post-login first switch, reloading PID 1 does not alter the already-running
  `user@<uid>.service` `RLIMIT_RTPRIO`/`RLIMIT_NICE` ceiling (and the user
  manager is intentionally not reloaded), so PipeWire uses `rtkit` for the
  remainder of that login and direct RT limits take effect automatically at the
  next login or reboot.
- `speakerguardd-legacy-gate` reads the off file and interface setting directly
  first so that if `speakerguardd-gate` ever fails to load, unswitched Macs
  keep their current sound working.

At every boot exactly one stack holds the speakers:
- on a kernel with only the legacy interface ("Speaker Volume Unlock"), the
  older daemons;
- on a kernel that serves both interfaces ("Speaker Protection Interface"),
  the older daemons until `aurora-speaker-upgrade` has switched this Mac
  (`/var/lib/aurora-speaker-upgrade/interface` says `v2`); after that v2,
  when qualified, and otherwise the kernel's own limit;
- on a v2-only kernel, v2 when qualified, else the kernel's floor.

## The gate on the older daemons

The package adds `60-speakerguardd-v2-gate.conf` to `speakersafetyd.service.d`,
`speakerguardd.service.d`, and `speakerguardd-k114.service.d`:

```ini
[Service]
ExecCondition=+/usr/lib/speakerguardd-v2/speakerguardd-legacy-gate
```

It is additive: it can only withhold an older daemon's start, never add one.
When the speaker card is already registered in `/sys/class/sound`, the gate
returns immediately; the 15 s timeout only bounds waiting for a late-probing
card. `omarchy-mac`'s `speaker-protection-select` runs the same gate before
selecting `"Speaker Volume Unlock"`.

## PipeWire

This package depends on Omarchy's stock `pipewire`. Upstream Aurora builds
`pipewire-speaker-graph>=3`. On stock PipeWire, a repeated volume or mute
update attenuates a second time on the voicing control, a mute cuts the graph's
input where the voicing control would fade, and PipeWire does not retry a start
refused by the kernel. The first two are quieter, never louder.

## Notes for Macs with prior hand-installed upstream v2 files

If a Mac previously ran upstream's `install-dev.sh` or installed an upstream
`speakerguardd.service` unit by hand, remove `/etc/systemd/system/speakerguardd.service`
(which collides with `60-speakerguardd-v2-gate.conf` on legacy `speakerguardd.service`)
and any hand-installed `~/.config/pipewire/pipewire.conf.d/sgv2-*.conf` or
`~/.config/wireplumber/wireplumber.conf.d/60-sgv2-*.conf` files so
`speakerguardd-v2-graph.service` and `selfcheck verify` see only the packaged
graph files.

## What it installs

| Path | What |
|---|---|
| `/usr/lib/speakerguardd-v2/` | Supervisor, `speakerguardd-provision`, `speakerguardd-gate`, `speakerguardd-legacy-gate`, `omarchy-mic-gate`, `speakerguardd-selfcheck`, `speakerguardd-session` |
| `speakerguardd-v2{,-provision,-selfcheck,-switchtest,-seat,-mic}.service`, `speakerguardd-v2-seat.path` | Upstream system units, renamed and gated with `50-omarchy-speaker-v2-off.conf` (`mic` also gated with `50-omarchy-mic-policy.conf`) |
| `speakerguardd-v2-sleep.service` | Suspend/wake speaker PCM teardown unit (no-op when v2 is stopped; omits `50-omarchy-speaker-v2-off.conf` so suspend before reboot still unlinks live amps) |
| `speakerguardd-v2-{session,graph,ready}.service` (user units) | Session helper, seat-user graph linker, and 3 s first-boot pre-desktop wait, each gated with `50-omarchy-speaker-v2-off.conf` |
| `/usr/lib/systemd/{system,user}-generators/speakerguardd-v2-rt-generator` | Emits the three `50-speakerguardd-rt.conf` templates from `/usr/share/speakerguardd/systemd/` only on switched v2 Macs without the off file |
| `60-speakerguardd-v2-gate.conf` in `speakersafetyd.service.d`, `speakerguardd.service.d`, `speakerguardd-k114.service.d` | Fail-open legacy daemon gate (`speakerguardd-legacy-gate`) |
| `/usr/lib/lv2/sgv2.lv2/` | Protection LV2 plugin |
| `/usr/bin/aurora-speaker-tuning` | Tuning reader, validator, and compiler |
| `/usr/share/speakerguardd/` | `gate.json`, `parity.json`, reference speaker/mic graphs, and RT drop-in templates |

## Turning v2 off

`/etc/omarchy-mac/no-speakerguardd-v2` is a persistent opt-out that survives
updates and restarts and takes effect for the active stack after a reboot:

```bash
sudo install -Dm644 /dev/null /etc/omarchy-mac/no-speakerguardd-v2
sudo systemctl stop aurora-speaker-upgrade-retry.timer aurora-speaker-upgrade.service speakerguardd-v2.service speakerguardd-v2-mic.service
```

Then reboot. Notes:
- `/var/lib/aurora-speaker-upgrade/interface` stays `v2`, so removing
  `/etc/omarchy-mac/no-speakerguardd-v2` and rebooting re-enables v2.
- Legacy speaker playback only returns on dual kernels for boards with a legacy
  profile (`speakersafetyd`, `speakerguardd` 0.1, or `speakerguardd-k114`);
  otherwise only the kernel's own volume limit holds the speakers.
- Because `50-omarchy-speaker-v2-off.conf` skips `speakerguardd-v2-graph.service`
  after reboot, harmless dangling symlinks pointing at `/run/speakerguardd-graph`
  may remain under `~/.config/{pipewire,wireplumber}` until removed or v2 is
  re-enabled. If PipeWire is restarted before reboot (via
  `/run/systemd/user/pipewire.service.d/10-speakerguardd-graph.conf`),
  `speakerguardd-provision graph-user` also honors
  `/etc/omarchy-mac/no-speakerguardd-v2` and removes its managed v2 links
  without re-linking v2 routing or raw-PCM rules; reboot to clear `/run` and
  switch the active stack cleanly.
- `speakerguardd-v2-sleep.service` intentionally omits `50-omarchy-speaker-v2-off.conf`
  (it is already a no-op when `speakerguardd-v2.service` is stopped) so a Mac
  that suspends before rebooting still tears down live speaker PCMs safely.
