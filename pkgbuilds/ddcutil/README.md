# ddcutil

Arch Linux ARM's `extra/ddcutil`, rebuilt on `aarch64` with one upstream-bound patch ignoring Apple Silicon internal `PA Semi SMBus` (`i2c-apple` / `i2c-pasemi-platform`) I2C adapters during DDC/CI display discovery. `[omarchy]` comes before `[extra]` in Omarchy's `pacman.conf`, so `aarch64` machines take this build instead of Arch Linux ARM's `3.0.2-1`, while `x86_64` machines stay on Arch's official `extra/ddcutil`.

## The patch

1. `0001-ignore-pasemi-smbus.patch` (ported from `aurora-silicon/alarm-aurora`): adds `"PA Semi SMBus"` to `ignorable_prefixes[]` in `src/sysfs/sysfs_simple.c` (`ignorable_i2c_device_sysfs_name()`). On Apple Silicon SoCs, `sysfs_is_soc_system()` returns `true`, so non-PCI I2C adapters with PCI class `0` are not skipped by class alone and fall back to name prefix matching. Without this entry, `ddcutil` (including `omarchy-brightness-display-ddc`) treats internal SoC SMBus buses hosting USB-C PD controllers, speaker amplifiers, and audio codecs as candidate DDC/CI display buses instead of restricting discovery to the external `apple-dcp DDC` adapters.

## Evidence

- `aarch64` (`omarchy-pkg-builder:latest-aarch64-edge`): `0001-ignore-pasemi-smbus.patch` applied with `--fuzz=0`; `makepkg -s` built cleanly; `make -C src/unit_tests/sysfs check` passed all 7 test suites (`89/89` checks, 0 failures); `namcap PKGBUILD` reported 0 warnings/errors; `bin/release-owners --check` and `bin/check-shadowed ddcutil` (`ours 3.0.2-1.1, extra 3.0.2-1`) passed.
- `m1-air` (`Apple M1` J313, `i2c-0`/`i2c-3`/`i2c-4` `PA Semi SMBus adapter`, `i2c-1`/`i2c-2` `apple-dcp DDC typec0`/`typec1`):
  - Stock `extra/ddcutil 3.0.2-1` `ddcutil detect --verbose` attempted all 5 buses (`/dev/i2c-0`..`/dev/i2c-4`).
  - Patched `ddcutil 3.0.2-1.1` `ddcutil detect --verbose` restricted candidates exclusively to `/dev/i2c-1` and `/dev/i2c-2` (`apple-dcp DDC`), and `ddcutil environment --verbose` reported `Detected 2 non-ignorable I2C buses` with `Device /dev/i2c-{0,3,4} is a SMBus or other ignorable device. Skipping.`

## Updates

Updates are reviewed (`"review": true`): a new upstream release opens a draft PR. Before marking one ready:

- Check whether upstream `rockowitz/ddcutil` includes `"PA Semi SMBus"` in `src/sysfs/sysfs_simple.c` (`ignorable_i2c_device_sysfs_name()`). Because the patch applies with `--fuzz=0`, surrounding context changes fail loudly in `prepare()`.
- `bin/check-shadowed` goes red when Arch Linux ARM's version passes this one; update the carry or retire it.
- Compare Arch's [PKGBUILD](https://gitlab.archlinux.org/archlinux/packaging/packages/ddcutil) for changed dependencies or configure flags.
- Set `pkgrel` to Arch Linux ARM's current `pkgrel` with `.1` after it (`1.1`), so `vercmp` stays ahead of the shadowed Arch Linux ARM build (`3.0.2-1`) while remaining below Arch's next build (`3.0.2-2`) for a forward-only upgrade once retired. Note that while published in `[omarchy]`, `pacman` still prefers `[omarchy]` over `[extra]` by repository order regardless of `pkgrel`.

## Retiring the carry

Before deleting the recipe, ensure `rc` and `stable` will not be left without the fix: either promote this patched build to `rc` and `stable` first, or wait until the `edge`, `rc`, and `stable` Arch Linux ARM mirror snapshots all carry the fixed upstream release (`bin/promote-channel` skips any package whose recipe is missing from `master` with `no recipe on this checkout`).

Once `edge`'s Arch Linux ARM mirror carries the fixed upstream release and `rc`/`stable` already carry either this patched build or the upstream fix on their own mirrors:

1. In one PR to `master`, delete `pkgbuilds/ddcutil/`, remove `ddcutil` from `release/shadowed-packages.txt`, run `bin/release-owners` to remove its entry from `release/owners.json`, and remove `pkgbuilds/ddcutil/README.md` from `.greptile/files.json`, then merge (`unpublish.yml` refuses packages still on `master`, and `bin/release-owners --check` requires `release/owners.json` to match the deleted recipe).
2. Unpublish `ddcutil` from each channel (`edge`, `rc`, `stable`) via `unpublish.yml` with `-f channels="<channel>"` only after that channel's own frozen Arch Linux ARM mirror snapshot carries the fixed upstream release (or pass `edge rc stable` together once all three mirrors carry it)—do not unpublish a channel while its mirror still snapshots `3.0.2-1`, or fresh installs on that channel will fall back to the unpatched package (see *Retire a package* in the repository README).
