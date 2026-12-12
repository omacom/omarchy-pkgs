# omvm-uid1-provider

omvm's experimental UID1 provider, an out-of-tree kernel module that only omvm's Apple Services tier uses (FairPlay and Apple Account sign-in in a macOS guest). Apple Services are experimental and so far tested on the J314c (M1 Max, T6001) only; the module is board-specific research code, see its [README](https://github.com/sapoepsilon/omvm/tree/main/contrib/apple-services/patches/standalone-fairplay/uid1-provider). Nothing pulls it in by default: `omarchy-macos-vm apple-services import` and `enable` install it when it is missing.

It is built from omvm's `contrib/apple-services/patches/standalone-fairplay/uid1-provider/` against `linux-aurora-headers`, with the kernel's own toolchain (`clang20`, `llvm20`, `lld20`), and installed at `/usr/lib/omvm-apple-services/omvm-uid1-provider.ko`, outside `/usr/lib/modules`, so nothing loads it on boot. omvm's pacman hook (`omvm-apple-helpers.hook`) re-pins its helpers to the new module whenever the package changes. The recipe follows omvm's own `packaging/omvm-uid1-provider/PKGBUILD`.

## The kernel

A module loads only into the kernel it was built for, so the package depends on that exact `linux-aurora=<pkgver>-<pkgrel>`. `prepare()` fails unless the installed `linux-aurora-headers` is that version, and `check()` that the module's vermagic is that kernel's release.

That pin would hold back every `linux-aurora` upgrade, so `.omarchy/package.json` names `linux-aurora` in `rebuild_on`: when edge publishes a new `linux-aurora`, `bin/sync-rebuilds` rewrites the `depends` pin (which also sets the exact `linux-aurora-headers` version in `makedepends`), records it in `rebuilt_against` and bumps `pkgrel`, and the rebuild PR publishes a module for the new kernel. Keep the `depends` entry a literal `linux-aurora=<version>` so it can.

## Updates

The recipe watches omvm's `main` branch and updates `_commit` and `pkgver` (`0.1.0.r{count}.g{commit:.7}`) together. If this repository also carries `omvm`, check that both recipes pin the same commit.

Run `bash test.sh` to check the source pin, kernel dependency, rebuild metadata and module path.
