# speakersafetyd

Asahi Linux's speaker safety daemon. It models the voice coil and magnet temperature of each Apple Silicon speaker from the amps' current and voltage sense, and cuts the gain before they overheat. `aurora-audio` and `omarchy-mac` depend on it.

Built from the AsahiLinux/speakersafetyd 3.0.0 tag plus one upstream commit (see below). asahi-alarm's J504 patch (full speaker names in `conf/apple/j504.conf`) is upstream commit 31c55fb, released in 2.0.2. Upstream relicensed to GPL-2.0-only in 3.0.0; the MIT notice for the older code ships beside it. The recipe keeps asahi-alarm's package name and a version at or above theirs, so a Mac that has asahi-alarm's build takes this one at its next update.

The unit, udev rule and configs install where asahi-alarm put them. `speakerguardd`'s drop-in (`/usr/lib/systemd/system/speakersafetyd.service.d/50-j700-guard.conf`) and `omarchy-mac`'s preset keep applying to `speakersafetyd.service`.

## Carried upstream commit

`0001-speakersafetyd.service-Preserve-runtime-dir-across-r.patch` is upstream commit [a87e6da562](https://github.com/AsahiLinux/speakersafetyd/commit/a87e6da5627150edd3ac45c622739c5998ebc3a1), unchanged. It adds `RuntimeDirectoryPreserve=restart` to `speakersafetyd.service` and is upstream's fix for [AsahiLinux/speakersafetyd#40](https://github.com/AsahiLinux/speakersafetyd/issues/40).

The daemon tells a restart from a first start by a flag file in `/run/speakersafetyd`. 3.0.0's unit lets systemd remove that directory whenever the service stops, so every restart, the automatic one after a crash included, came up as a cold boot: coils assumed below the limit and gains preset to no reduction. With the commit a restart starts warm, from the worst-case coil temperature. A stop followed by a start still starts cold, and so does a reboot.

The commit is three commits past 3.0.0, the newest tag. Drop the patch, its `source` and checksum entries and the `patch` line in `prepare()` at the next upstream tag: the build fails in `prepare()` once a release includes it.
