# fex-emu

Aurora Silicon's fork of FEX-Emu (`https://github.com/aurora-silicon/fex`),
built for Apple Silicon Macs running `linux-aurora` with `user4k=on`.

Compared to stock upstream `FEX-2611.1`, `aurora-silicon/fex` (`735512b558`)
includes all `FEX-2611.1` fixes plus:

- Native Steam `FEXCompatTool` launch setup (`aurora-silicon/fex#67`).

- Elevated-execution configuration/environment/seccomp hardening and binfmt
  registration without the `C` flag (`aurora-silicon/fex#42`).
- Apple Silicon hardware TSO (`PR_SET_MEM_MODEL`) and hardware `APFLG` x86
  parity/adjust flags.
- Async signal hardening for Wine/Proton threads (`aurora-silicon/fex#34`),
  ThunksDB `@PREFIX_LIB@` Arch rootfs resolution (`aurora-silicon/fex#81`),
  root FUSE isolation and `bpf`/`perf_event_open` passthrough (`#76`–`#78`),
  and Apple Silicon JIT/syscall fast paths and stability fixes (`#30`, `#35`–`#88`).
- Aurora `user4k` integration: `FEXServer` spawns `erofsfuse`/`squashfuse`
  with native 16 KiB pages, reads `/run/fex-emu/Config.json` over the global
  `/usr/share/fex-emu/Config.json` while `aurora-fex-mesa.service` is mounted,
  and mounts `/usr/share/fex-emu/RootFS/default.erofs` below
  `mesa-aurora-fex-guest`'s overlay at `/usr/share/guestos/fex-mesa`.

The split package `fex-emu-steam` installs the portable `FEX (Aurora)` Steam
compatibility tool under `/usr/share/steam/compatibilitytools.d/fex-aurora`.
Package names stay lower case and `fex-emu` provides/conflicts/replaces
`asahi-alarm`'s `FEX-Emu`.
