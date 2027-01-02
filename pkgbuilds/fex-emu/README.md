# fex-emu

Aurora Silicon's fork of FEX-Emu (`https://github.com/aurora-silicon/fex`),
built for Apple Silicon Macs running `linux-aurora`.

Compared to stock upstream `FEX-2611.1`, `aurora-silicon/fex` (`777ad8649c`)
includes all `FEX-2611.1` fixes plus:

- Native Steam launch support through `FEXCompatTool`, with per-game
  configuration and Steam path queries (`aurora-silicon/fex#67` and `#133`).
- Xwayland keyboard support for 32-bit and 64-bit x86 games linked to X11
  or GLFW. If `XkbGetKeyboard` returns `NULL` for a full query of the core
  keyboard, FEX retries without the geometry (`aurora-silicon/fex#134`).
- Less writable memory, so the sandboxed page processes of Electron, Chromium
  and Steam stay within their data limit (`aurora-silicon/fex#257`).
- Elevated-execution configuration/environment/seccomp hardening and binfmt
  registration without the `C` flag (`aurora-silicon/fex#42`).
- Apple Silicon hardware TSO (`PR_SET_MEM_MODEL`) and hardware `APFLG` x86
  parity/adjust flags.
- Async signal hardening for Wine/Proton threads (`aurora-silicon/fex#34`),
  ThunksDB `@PREFIX_LIB@` Arch rootfs resolution (`aurora-silicon/fex#81`),
  root FUSE isolation and `bpf`/`perf_event_open` passthrough (`#76`–`#78`),
  and Apple Silicon JIT/syscall fast paths and stability fixes.
- FEX, FEXBash and FEXGetConfig switch to 4 KiB pages by themselves
  (`aurora-silicon/fex#228`).

This package adds, with its own patches and units:

- If the RootFS is missing, FEX names the package to install (`0001`).
- `FEXServer` starts `erofsfuse`/`squashfuse` with native 16 KiB pages
  (`0002`).
- FEX reads `/run/fex-emu/Config.json` over the global
  `/usr/share/fex-emu/Config.json` while `aurora-fex-mesa.service` is active
  (`0003`).
- A systemd mount unit puts `/usr/share/fex-emu/RootFS/default.erofs` below
  `mesa-aurora-fex-guest`'s overlay at `/usr/share/guestos/fex-mesa`.

The split package `fex-emu-steam` installs the portable `FEX (Aurora)` Steam
compatibility tool under `/usr/share/steam/compatibilitytools.d/fex-aurora`.
Package names stay lower case and `fex-emu` provides/conflicts/replaces
`asahi-alarm`'s `FEX-Emu`.
