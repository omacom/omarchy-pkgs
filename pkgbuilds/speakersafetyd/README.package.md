# speakersafetyd

Asahi Linux's speaker safety daemon. It models the voice coil and magnet temperature of each Apple Silicon speaker from the amps' current and voltage sense, and cuts the gain before they overheat. `aurora-audio` and `omarchy-mac` depend on it.

Built from the AsahiLinux/speakersafetyd 3.0.0 tag plus one fix (see below). asahi-alarm's J504 patch (full speaker names in `conf/apple/j504.conf`) is upstream commit 31c55fb, released in 2.0.2. Upstream relicensed to GPL-2.0-only in 3.0.0; the MIT notice for the older code ships beside it. The recipe keeps asahi-alarm's package name and a version at or above theirs, so a Mac that has asahi-alarm's build takes this one at its next update.

The unit, udev rule and configs install where asahi-alarm put them. `speakerguardd`'s drop-in (`/usr/lib/systemd/system/speakersafetyd.service.d/50-j700-guard.conf`) and `omarchy-mac`'s preset keep applying to `speakersafetyd.service`.

## ISENSE readback

`verify-isense-readback.patch` changes two lines in `Mixer::new`. After turning a speaker's ISENSE switch on, 3.0.0 reads back and asserts the VSENSE switch a second time, so an ISENSE that does not stay on goes unnoticed: the daemon then sees zero current, models zero power, and only cools the coils while the speakers are unlocked. With the patch it reads back ISENSE, and that case panics at startup, so the kernel keeps the speakers locked. Speakers whose sense switches stay on start as before. No profile or limit changes.

The same change is part of aurora-silicon/speakersafetyd [bc02275](https://github.com/aurora-silicon/speakersafetyd/commit/bc02275266a0824f9bbb2fa2f970b8b737f1c319) (Acelogic); only that hunk is carried. AsahiLinux/speakersafetyd `main` still reads VSENSE twice. When a new upstream tag fixes it, `patch` fails in `prepare()`: drop the patch, its `source` and checksum entries and the `patch` line.
