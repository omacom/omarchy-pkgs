# pipewire

Arch Linux ARM's `extra/pipewire` (all 20 split packages, `epoch=1` matching `extra/pipewire 1:1.6.12-1`), rebuilt on `aarch64` with the upstream-bound Aurora patches carried by `aurora-silicon/alarm-aurora`. `[omarchy]` comes before `[extra]` in Omarchy's `pacman.conf`, so `aarch64` machines take this build instead of Arch Linux ARM's `1:1.6.12-1`, while `x86_64` machines stay on Arch's official `extra/pipewire`.

`pipewire-audio` also declares `provides=(pipewire-speaker-graph=3)` matching `alarm-aurora` (level 1 = `1006`, level 2 = `1007`/`1008`/`1010`, level 3 = `1015`).

## The patches

18 upstream-bound patches carried from `aurora-silicon/alarm-aurora` (`1000`–`1015`, `1017`, `1018`; `alarm-aurora`'s `1016` async slot-parity patch is intentionally omitted because its shared-IO slot swapping and idle-driver cycle alignment introduce multi-follower/shared-memory races and it is not required by `pipewire-speaker-graph=3`):

1. `1000`–`1004` (`module-raop`, `module-raop-sink`, `module-raop-discover`): AirPlay sender reliability fixes — match HomePod 403 replies missing `CSeq` to the oldest pending request (`1000`), warn with receiver/request/status on refusal (`1001`), derive default `sess.latency.msec` from whole packets (`1002`), reload a self-unloaded RAOP sink with exponential backoff (`1003`), and bound `OPTIONS`..`RECORD` setup to 10 s (`1004`).
2. `1005`, `1006`, `1015`, `1017` (`spa/plugins/filter-graph`, `module-filter-chain`):
   - `1005`: track LV2/LADSPA plugin latency notify ports after activation via an atomic SPSC snapshot (`SPA_ATOMIC_STORE`/`SPA_ATOMIC_LOAD`) and main-loop event so filter-chain speaker graphs publish live `ProcessLatency` without reading `control_data[0]` concurrently from the main loop; adds `test-filter-graph-latency` (serial + concurrent pthread coverage).
   - `1006`: keep converter `softVolumes` at unity on repeated volume/mute `Props` updates when the graph carries volume on its own controls (preventing `-31 dB` double attenuation on repeated slider/unmute updates) while forwarding standalone `softMute` updates and avoiding synthesizing `softMute` on software-volume-only updates; adds `test-filter-graph-volume`.
   - `1015`: add opt-in `soft-mute = false` volume control key so plugins that ramp mute internally (`speakerguardd-v2`) keep receiving input instead of filtering a step cut to silence; extends `test-filter-graph-volume`.
   - `1017`: connect `NULL` process buffers like unlinked ports (silence/discard or `NULL` when supported) instead of retaining a potentially freed previous-cycle buffer in LV2 `run()`; adds `test-filter-graph-process`.
3. `1007`, `1008`, `1010` (`spa/plugins/alsa/alsa-pcm.c`): back off refused `snd_pcm_start()` by one period and rate-limit logs (`-EPERM` at info level, `1007`), treat `-EBADFD`/`-ESTRPIPE` on a `SND_PCM_STATE_SUSPENDED` PCM after system sleep as expected info (`1008`), and drop + clear `state->prepared` on failed start or `spa_alsa_close()` so later starts re-prepare instead of failing with `-EPIPE` (`1010`).
4. `1009`, `1011`, `1012` (`spa/plugins/alsa`): attach HDMI/DP ELD `device.product.name` as `hdmi.product.name` (`1009`, upstream `efb5aa06`), re-announce single-port HDMI/DP nodes when ELD arrives late after card setup (`1011`), and expose the ELD product name as `node.description`, `node.nick`, and `SPA_PARAM_ROUTE_description` (`1012`, scoped strictly to ports where ACP populates `PA_PROP_DEVICE_PRODUCT_NAME` from ELD).
5. `1013`, `1014` (`src/pipewire/impl-node.c`): backport upstream `pipewire#5408` (`b71b90721d`, `2daeb938a8`) fixing driver pending-state stalls and XRUN pops on seek/pause/short sounds (`1014` is additionally guarded to skip async nodes not counted in `required` and nodes owned by another `data_loop`).
6. `1018` (`src/gst`): reject empty or unfixed `gstpipewiresrc` format intersections cleanly instead of hanging on an assertion, and unref `possible_caps` on connect error; adds the `src-caps` GStreamer format test.

## Evidence

- `aarch64` (`omarchy-pkg-builder:latest-aarch64-edge`): all 18 carried patches (`1000`–`1015`, `1017`, `1018`) verified against `b2sums` and applied with `--fuzz=0`; full 20-split-package `makepkg -s` built cleanly (`pipewire 1:1.6.12-1.1` through `pulse-native-provider`) with **75/75** `meson test` suites passing, and after hardening `1005`/`1006`/`1014` and omitting `1016` both `x86_64` (`75/75` full suite) and `aarch64` (`makepkg -o` + targeted compile and unit tests: `test-filter-graph-latency` incl. concurrent pthread, `test-filter-graph-volume` incl. standalone `softMute` and software-volume-only preservation, `test-filter-graph-process`, `test-context`, `test-loop`, `test-client`) passed with 0 failures; `pipewire-audio` `.PKGINFO` exposes `provides = pipewire-speaker-graph=3`; `vercmp 1:1.6.12-1.1 1:1.6.12-1 == 1` and `vercmp 1:1.6.12-2 1:1.6.12-1.1 == 1`; `bin/release-owners --check` (0 new approvals), `bin/check-shadowed pipewire` (`20 shadowed, none behind`), `helpers/upstream-watch.py check pkgbuilds/pipewire`, and all `tests/*` recipe validators passed.
- Bare-metal `m1-air` (`Apple M1` J313, `linux-aurora 7.3.0`, `lsp-plugins-lv2 1.2.38-1`), non-invasive A/B against stock `extra/pipewire 1:1.6.12-1` via `LD_LIBRARY_PATH` + `SPA_PLUGIN_DIR` + `PIPEWIRE_MODULE_DIR`:
  - `ldd -r`: 0 undefined symbols across `libpipewire-0.3.so.0`, `libspa-filter-graph.so`, `libspa-alsa.so`, `libpipewire-module-raop-sink.so`, `libpipewire-module-raop-discover.so`, and `libgstpipewire.so`.
  - `1005` (`loud_comp_stereo` LV2 with `fft=2`): stock `before=0.0 after=0.0` vs patched `before=0.0 after=1024.0`.
  - `1006` (repeated `channelVolumes=0.027` without `softVolumes`): stock `n_soft=0` vs patched `n_soft=1 soft0=1.000`.
  - `1015` (`soft-mute = false` + mute): stock logged `unexpected volume key 'soft-mute'` and emitted `soft0=0.000 soft_mute=1` vs patched `soft0=1.000 soft_mute=0`.
  - `1017` (`NULL` input buffer after `1.0` buffer): stock re-read the previous buffer (`out2=1.0`) vs patched silence (`out2=0.0`).
  - Isolated `pipewire -c pipewire.conf` daemon started and answered `pw-cli info 0` (`PipeWire:Interface:Core/4`, version `1.6.12`) cleanly.

## Updates

Updates are reviewed (`"review": true`): a new upstream release opens a draft PR, while `rebuild_on` (`libcamera`, `libfdk-aac`, `roc-toolkit`) triggers automated dependency rebuilds when those Arch Linux ARM sonames advance. Before marking an upstream release PR ready:

- Check which carried patches (`1000`–`1015`, `1017`, `1018`) are already present in the new upstream release and drop those that landed. All patches apply with `--fuzz=0`, so surrounding context changes fail loudly in `prepare()`.
- `bin/check-shadowed` goes red when Arch Linux ARM's version passes this one; update the carry or retire it.
- Compare Arch's [PKGBUILD](https://gitlab.archlinux.org/archlinux/packaging/packages/pipewire) and Arch Linux ARM's `extra/pipewire` for changed dependencies, split packages, configure flags, or install hooks.
- Keep `epoch=1` matching Arch Linux ARM's `extra/pipewire` and set `pkgrel` to Arch Linux ARM's current `pkgrel` with `.1` after it (`1.1`), so `vercmp` stays ahead of the shadowed build (`1:1.6.12-1`) while remaining below Arch Linux ARM's next build (`1:1.6.12-2`) for a forward-only upgrade once retired. Note that while published in `[omarchy]`, `pacman` still prefers `[omarchy]` over `[extra]` by repository order regardless of `pkgrel`.

## Retiring the carry

Before deleting the recipe, ensure `rc` and `stable` will not be left without these fixes (and that no published package still depends on `pipewire-speaker-graph`): either promote this patched build to `rc` and `stable` first, or wait until the `edge`, `rc`, and `stable` Arch Linux ARM mirror snapshots all carry the fixed upstream release (`bin/promote-channel` skips any package whose recipe is missing from `master` with `no recipe on this checkout`).

Once `edge`'s Arch Linux ARM mirror carries the fixed upstream release and `rc`/`stable` already carry either this patched build or the upstream fix on their own mirrors:

1. In one PR to `master`, delete `pkgbuilds/pipewire/`, remove all 20 PipeWire package names from `release/shadowed-packages.txt`, run `bin/release-owners` to remove `pipewire` from `release/owners.json`, and remove `pkgbuilds/pipewire/README.md` from `.greptile/files.json`, then merge (`unpublish.yml` refuses packages still on `master`, and `bin/release-owners --check` requires `release/owners.json` to match the remaining recipes).
2. Unpublish `pipewire` from each channel (`edge`, `rc`, `stable`) via `unpublish.yml` with `-f channels="<channel>"` only after that channel's own frozen Arch Linux ARM mirror snapshot carries the fixed upstream release (or pass `edge rc stable` together once all three mirrors carry it)—do not unpublish a channel while its mirror still snapshots `1:1.6.12-1`, or fresh installs on that channel will fall back to the unpatched package (see *Retire a package* in the repository README).
