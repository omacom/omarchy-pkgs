# Steam launcher for Apple Silicon

`omarchy-steam-fex` provides `omarchy-launch-steam` for Apple Silicon's
`user4k`-native Steam and Aurora FEX stack (`steam`, `aurora-userpages`,
`fex-emu`, `fex-emu-steam`, and `mesa-aurora-fex-guest`).

## Launch order on Apple Silicon (`aarch64`)

1. Exports `STEAM_COMPAT_GRAPHICS_PROVIDER=/usr/share/guestos/aurora-fex-mesa/graphics_provider.json`
   when readable and not already set by the caller (overridable via
   `AURORA_FEX_GRAPHICS_PROVIDER`).
2. **Native 4K Steam (preferred whenever `user4k` is active)**:
   - Exports `STEAM_GAME_LAUNCH_SHELL=/usr/lib/omarchy-steam-fex/omarchy-steam-launch-shell`
     when unset.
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

## Aurora FEX for Steam Linux Runtime games

Steam's arm64 client hardcodes Valve's `FEX-Emu` (AppID `3127680`) as the
emulator for Steam Linux Runtime 1.0/2.0/3.0/4.0. The launch shell redirects
the `run` and `waitforexitandrun` commands that Steam builds for these runtimes
to Aurora's `fex-aurora`.

A launch keeps Valve's `FEX-Emu` when any of these is true:

- `/usr/share/steam/compatibilitytools.d/fex-aurora` has no executable
  `fex-compat-tool`. `AURORA_FEX_STEAM_TOOL` overrides the directory. It must be
  an absolute path without an apostrophe or a colon.
- The game uses an x86 Proton build. These are untested with `fex-aurora`.
- `STEAM_COMPAT_DATA_PATH` is empty.
- `STEAM_COMPAT_TOOL_PATHS` does not list Valve's FEX.
- The path of Valve's FEX or of the runtime contains an apostrophe.
- The launch options put a program before `%command%`, such as `mangohud`,
  `gamemoderun`, or `env`.
- The launch options use a `$` or backtick expansion before `%command%`, or
  assign `STEAM_COMPAT_DATA_PATH` or `STEAM_COMPAT_TOOL_PATHS`. Other plain
  `NAME=value %command%` assignments are redirected.

Native arm64 games, arm64 Proton builds, and games set to `FEX (Aurora)` run
unchanged. Selecting a Steam Linux Runtime, or another non-Proton tool that runs
inside an x86 one, is still redirected.

Some games ship their own FEX defaults for TSO and multiblock. If you override a
game's ARM translation options in Steam, `fex-aurora` ignores the defaults for
any option you did not set. Valve's `FEX-Emu` keeps them.

To keep Valve's `FEX-Emu` for every game, set `OMARCHY_STEAM_USE_VALVE_FEX=1`
(or your own `STEAM_GAME_LAUNCH_SHELL`) and restart Steam. Set these variables
and `AURORA_FEX_STEAM_TOOL` before Steam starts. They have no effect in a game's
launch options, because Steam runs the launch shell before it evaluates them.

Only `omarchy-launch-steam` enables the redirect. The user's desktop override
that `omarchy-launch-steam --prepare` creates uses it, including for `steam://`
URLs. The desktop entry from the `steam` package starts `/usr/bin/steam`, which
keeps Valve's `FEX-Emu`.

## Desktop entry and tests

`omarchy-launch-steam --prepare` creates the current user's desktop override
with `Exec=omarchy-launch-steam %U` if missing, and applies the UI patch when a
legacy client UI chunk matches. Existing overrides and symlinks are preserved.

Runtime dependencies are declared in `package()` so assembling and testing the
scripts does not require the Apple Silicon gaming stack in the build container.
`check()` and `test.sh` run the offline launcher and launch shell tests:

```sh
pkgbuilds/omarchy-steam-fex/test.sh
```
