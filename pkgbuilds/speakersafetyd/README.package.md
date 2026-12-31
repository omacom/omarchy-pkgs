# speakersafetyd

Asahi Linux's speaker safety daemon. It models the voice coil and magnet temperature of each Apple Silicon speaker from the amps' current and voltage sense, and cuts the gain before they overheat. `aurora-audio` and `omarchy-mac` depend on it.

Built from the AsahiLinux/speakersafetyd 3.0.0 tag plus one fix (see below). asahi-alarm's J504 patch (full speaker names in `conf/apple/j504.conf`) is upstream commit 31c55fb, released in 2.0.2. Upstream relicensed to GPL-2.0-only in 3.0.0; the MIT notice for the older code ships beside it. The recipe keeps asahi-alarm's package name and a version at or above theirs, so a Mac that has asahi-alarm's build takes this one at its next update.

The unit, udev rule and configs install where asahi-alarm put them. `speakerguardd`'s drop-in (`/usr/lib/systemd/system/speakersafetyd.service.d/50-j700-guard.conf`) and `omarchy-mac`'s preset keep applying to `speakersafetyd.service`.

## Sense period after closed startup probe

`skip-closed-probe-period.patch` carries Aurora Silicon's `0002-skip-a-sense-period-read-after-a-probe-closed-the-speakers.patch` (from `aurora-silicon/debian-aurora`, rebased on 3.0.0).

When WirePlumber/PipeWire probes the speaker PCM at startup and closes it, the sense PCM can still hold buffered samples while the kernel resets `"Speaker Sample Rate"` back to `0`. If `speakersafetyd` reads that sense period (either immediately or as a short read when waking from suspend via `snd_pcm_suspend_all()`) before any playback rate was seen, 3.0.0 panics with `"Invalid sample rate"` and restarts. Repeated restarts can hit systemd's start limit and leave the speakers muted at the kernel floor.

With the patch, a period with `known == 0` and `cur == 0` is logged and skipped without crediting the elapsed time as cooling (`last_update = Instant::now()`). Negative rates still panic so the daemon fails safe, and any previously known rate continues to be used after the speakers close. When a new upstream tag includes this handling, `patch` fails in `prepare()`: drop the patch, its `source`/`sha256sums` entries, and the `patch` line.
