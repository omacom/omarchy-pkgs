# Steam launcher for Apple Silicon

`omarchy-steam-fex` provides `omarchy-launch-steam` for Apple Silicon's
`user4k`-native Steam and Aurora FEX stack (`steam`, `aurora-userpages`,
`fex-emu`, `fex-emu-steam`, and `mesa-aurora-fex-guest`).

## Launch order on Apple Silicon (`aarch64`)

1. Exports `STEAM_COMPAT_GRAPHICS_PROVIDER=/usr/share/guestos/aurora-fex-mesa/graphics_provider.json`
   when readable and not already set by the caller (overridable via
   `AURORA_FEX_GRAPHICS_PROVIDER`).
2. **Native 4K Steam (preferred whenever `user4k` is active)**:
   - If the current process already has 4 KiB pages (`getconf PAGESIZE == 4096`),
     raises the soft open-file limit to the hard limit and execs `steam "$@"`.
   - Else if `userpages 4k true` succeeds (`aurora-userpages` on a `user4k=on`
     Aurora kernel), raises the soft open-file limit and execs
     `userpages 4k steam "$@"`.
   - Else if `/usr/lib/steam/steam-4k-pages true` succeeds, execs `steam "$@"`.
   - This path takes precedence even if a legacy `~/.local/share/fex-steam`
     installation and `muvm` remain on disk from an older Omarchy release.
3. **Deprecated `muvm` microVM fallback** (opt-in via `OMARCHY_STEAM_FORCE_MUVM=1`
   or when booted with `user4k=off`):
   - Only used if `muvm`, `FEXBash`, and
     `~/.local/share/fex-steam/steam-launcher/bin_steam.sh` are all present,
     printing a deprecation notice to stderr because `muvm` GPU passthrough is
     not supported on Aurora 7.3+. `muvm` is an optional dependency and is no
     longer pulled in by default.
   - Retains the legacy `-cef-force-occlusion` and Steam UI network
     initialization chunk patch (`-noverifyfiles` after initial bootstrap).
4. **Fallback**: execs `steam "$@"` without modifying user files.

`omarchy-launch-steam --prepare` creates `applications/steam.desktop` under an absolute `XDG_DATA_HOME` or the default `~/.local/share`. It marks new entries with `X-Omarchy-Steam-FEX=true` so removal can recognize the generated launcher. Existing overrides and symlinks are preserved. Preparation also applies the UI patch when a legacy client UI chunk matches.

Runtime dependencies are declared in `package()` so assembling and testing the
scripts does not require the Apple Silicon gaming stack in the build container.
`check()` and `test.sh` run the offline launcher tests:

```sh
python pkgbuilds/omarchy-steam-fex/test-launcher.py
```
