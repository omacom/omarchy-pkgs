# alsa-utils

Arch Linux ARM's `extra/alsa-utils`, rebuilt on `aarch64` with one upstream-bound patch so `alsactl restore` skips ALSA mixer controls locked by another process (`SNDRV_CTL_IOCTL_ELEM_LOCK`) instead of attempting to write them and logging `EPERM`. `[omarchy]` comes before `[extra]` in Omarchy's `pacman.conf`, so `aarch64` machines take this build instead of Arch Linux ARM's `1.2.16-1`, while `x86_64` machines stay on Arch's official `extra/alsa-utils`.

## The patch

1. `0001-alsactl-skip-locked-controls.patch` (ported from `aurora-silicon/alarm-aurora`, authored by Ryan Murray): in `alsactl/state.c` (`set_control()`), skips any control where `snd_ctl_elem_info_is_locked(info) && !snd_ctl_elem_info_is_owner(info)`, matching how inactive and read-only controls are already handled. On Apple Silicon Macs, `speakersafetyd` locks speaker amplifier gain, volume, and I/V sense controls; whenever `alsactl restore` runs while `speakersafetyd` holds those locks, stock `alsactl` logs `Cannot write control ... : Operation not permitted` for each locked control.

## Evidence

- `aarch64` (`omarchy-pkg-builder:latest-aarch64-edge`): verified upstream PGP signature against vendored ALSA Release Team key `F04DF50737AC1A884C4B3D718380596DA6E59C91`; `0001-alsactl-skip-locked-controls.patch` applied with `--fuzz=0`; `makepkg -s` built cleanly; `make -k check` passed (`2/2` tests: `mapper-test`, `container-test`); `namcap PKGBUILD` reported 0 warnings/errors; `bin/release-owners --check` and `bin/check-shadowed alsa-utils` (`ours 1.2.16-1.1, extra 1.2.16-1`) passed.
- `m1-air` (`Apple M1` J313, `hw:AppleJ313` with `speakersafetyd` active holding 10 locked controls, 9 writable):
  - Stock `extra/alsa-utils 1.2.16-1`: `alsactl restore 1` emitted 9 `Cannot write control ... : Operation not permitted` errors (`Left/Right Speaker Playback Volume`, `Left/Right Amp Gain Volume`, `Speaker Volume Unlock`, `Left/Right ISENSE/VSENSE Switch`).
  - Patched `alsa-utils 1.2.16-1.1`: `alsactl restore 1` exited `0` with 0 errors and empty stderr, while `alsactl -d restore 1` confirmed all 38 unlocked controls still restored cleanly and `speakersafetyd` remained active.

## Updates

Updates are reviewed (`"review": true`): a new upstream release opens a draft PR. Before marking one ready:

- Check whether upstream `alsa-project/alsa-utils` skips externally locked controls in `alsactl/state.c` (`set_control()`). Because the patch applies with `--fuzz=0`, surrounding context changes fail loudly in `prepare()`.
- `bin/check-shadowed` goes red when Arch Linux ARM's version passes this one; update the carry or retire it.
- Compare Arch's [PKGBUILD](https://gitlab.archlinux.org/archlinux/packaging/packages/alsa-utils) for changed dependencies, configure options, tmpfiles, or PGP keys.
- Set `pkgrel` to Arch Linux ARM's current `pkgrel` with `.1` after it (`1.1`), so `vercmp` stays ahead of the shadowed Arch Linux ARM build (`1.2.16-1`) while remaining below Arch's next build (`1.2.16-2`) for a forward-only upgrade once retired. Note that while published in `[omarchy]`, `pacman` still prefers `[omarchy]` over `[extra]` by repository order regardless of `pkgrel`.

## Retiring the carry

Before deleting the recipe, ensure `rc` and `stable` will not be left without the fix: either promote this patched build to `rc` and `stable` first, or wait until the `edge`, `rc`, and `stable` Arch Linux ARM mirror snapshots all carry the fixed upstream release (`bin/promote-channel` skips any package whose recipe is missing from `master` with `no recipe on this checkout`).

Once `edge`'s Arch Linux ARM mirror carries the fixed upstream release and `rc`/`stable` already carry either this patched build or the upstream fix on their own mirrors:

1. In one PR to `master`, delete `pkgbuilds/alsa-utils/`, remove `alsa-utils` from `release/shadowed-packages.txt`, run `bin/release-owners` to remove its entry from `release/owners.json`, and remove `pkgbuilds/alsa-utils/README.md` from `.greptile/files.json`, then merge (`unpublish.yml` refuses packages still on `master`, and `bin/release-owners --check` requires `release/owners.json` to match the deleted recipe).
2. Unpublish `alsa-utils` from each channel (`edge`, `rc`, `stable`) via `unpublish.yml` with `-f channels="<channel>"` only after that channel's own frozen Arch Linux ARM mirror snapshot carries the fixed upstream release (or pass `edge rc stable` together once all three mirrors carry it)—do not unpublish a channel while its mirror still snapshots `1.2.16-1`, or fresh installs on that channel will fall back to the unpatched package (see *Retire a package* in the repository README).
