# triforce-lv2

James Calligeros' beamformer for the three-microphone arrays in Apple Silicon laptops, an LV2 plugin. `aurora-audio` depends on `triforce-lv2>=0.2.0` for its microphone chain.

Built from the chadmed/triforce 0.3.2 tag with upstream commit `c109caeb000a` (`chadmed/triforce#12`, steering vector phase fix) backported. The recipe follows asahi-alarm's: same name, same `pkgver`, a higher `pkgrel`, so a Mac that has asahi-alarm's build takes this one at its next update. The plugin installs to `/usr/lib/lv2/triforce.lv2/`, as before.

Triforce is GPL-2.0-or-later (its `Cargo.toml`, `LICENCE.txt` and source headers), not MIT as asahi-alarm's recipe declares.

## Updates

Updates are reviewed (`"review": true`): a new upstream tag opens a draft PR. Before marking one ready:

- Keep `0001-fix-steering-vector-phase.patch` (backport of `chadmed/triforce` `c109caeb`, #12), its `source`/`sha256sums` entries, and the `patch` line in `prepare()` across `0.4.0` (which still has the faulty phase formula).
- The patch is applied with `--fuzz=0`, so a release that already includes `c109caeb` fails loudly at `prepare()`: drop the patch, its `source`/`sha256sums` entry, and the `patch` line on the PR branch.
