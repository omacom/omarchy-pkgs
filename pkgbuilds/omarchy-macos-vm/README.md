# omarchy-macos-vm

Sets an Apple Silicon Mac up as a host for macOS guest VMs run by [omvm](https://github.com/sapoepsilon/omvm). The source is `omarchy-macos-vm/` in [omacom/omarchy-mac-pkgs](https://github.com/omacom/omarchy-mac-pkgs), with its own version and tests. The recipe pins an exact `main` commit and packages only that directory; `prepare()` copies it away from the rest of the checkout before `check()` runs its tests.

## Scope

The package is aarch64-only and in no group, so no Mac gets it by default. It is installed by the image when the installer's macOS VM box is ticked, or later by the menu's Install › macOS (`omarchy-pkg-add omarchy-macos-vm && omarchy-macos-vm install`). On first boot with `/etc/omarchy/macos-vm.enabled`, or on `omarchy-macos-vm install`, its setup installs `qemu-vmapple`, `mesa-honeykrisp-vmapple` and `omvm`, and creates the VM. It changes no kernel command line: QEMU's vmapple machine enables the macOS-guest KVM capabilities per VM.

## The stack

| Package | What |
| --- | --- |
| `linux-aurora` | Carries the macOS-guest KVM support as per-VM capabilities (`KVM_CAP_ARM_NISV_LDST` `0x1000`, `KVM_CAP_ARM_APPLE_PAUTH` `0x1001`, placeholder numbers until KVM assigns them) that only a VM asking for them gets. It offers `KVM_CAP_ARM_APPLE_PAUTH`, which every macOS guest needs, only on M1 and M2 cores, so macOS VMs need an M1 or M2 host. |
| `qemu-vmapple` | QEMU's vmapple machine with the reims-vgpu GPU and omvm's patches, in `/usr/lib/qemu-vmapple`, plus the Apple-services QEMU in `/usr/lib/omvm-apple-services`. Nothing in `/usr/bin`. |
| `mesa-honeykrisp-vmapple` | Patched Honeykrisp Vulkan driver in `/usr/lib/mesa-honeykrisp-vmapple`, never in `/usr/share/vulkan/icd.d`, so the host's Mesa is untouched. |
| `omvm` | The VM manager. |
| `omvm-uid1-provider` | omvm's experimental UID1 module for Apple Services, built for one exact `linux-aurora` and rebuilt with it. `omarchy-macos-vm apple-services import` and `enable` install it when it is missing. |

## Version

`0.1.0-17` sorts above `0.1.0-16`, the last build of the hook from the developer repository that beta Macs used before this recipe.

## Updates

The recipe is not synced (`"sync": false`): `pkgver` is the `omarchy-macos-vm/version` file at the pinned commit, which no upstream watch can read, so updates are reviewed pins, never a branch:

1. Set `_commit` to the full omacom/omarchy-mac-pkgs `main` SHA and `pkgver` to `omarchy-macos-vm/version` at that commit.
2. Reset `pkgrel` to 1 when `pkgver` increases; bump it to re-pin or rebuild the same version.
