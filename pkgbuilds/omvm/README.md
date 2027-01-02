# omvm

Runs macOS guest VMs under KVM on Apple Silicon Omarchy hosts, from [sapoepsilon/omvm](https://github.com/sapoepsilon/omvm). It ships no Apple software. It is pulled in by `omarchy-macos-vm`'s setup, never by default.

The recipe is omvm's `packaging/aur/PKGBUILD`, pinned to a full commit. `pkgver` is `0.1.0.r<commits>.g<short sha>` of that commit, and `prepare()` fails unless the checkout is that commit and, in a full clone, the count matches.

`epoch=1` stays: omarchy-mac-pkgs shipped omvm as `1:0.1.0.r<commits>…`, so without it this package sorts below what those Macs have installed and pacman never offers it as an upgrade.

## Updates

The recipe watches omvm's `main` branch: each new commit there sets `_commit` and `pkgver` (`0.1.0.r{count}.g{commit:.7}`) together. If this repository also carries `omvm-uid1-provider`, check that its `_commit` matches when updating both recipes.

When omvm's QEMU patches change, bump `qemu-vmapple` too (its `_omvm_commit`); that recipe is not synced.

`bin/sync-rebuilds` bumps `pkgrel` when Hyprland changes on aarch64.
