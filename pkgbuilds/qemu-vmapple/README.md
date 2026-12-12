# qemu-vmapple

QEMU's vmapple machine on KVM with the reims-vgpu GPU, for omvm's macOS guests. It builds [steelbrain/qemu-reims-vgpu](https://github.com/steelbrain/qemu-reims-vgpu) with omvm's QEMU and USB patches, linked statically with [reims-vgpu](https://github.com/steelbrain/reims-vgpu) and [metal2vulkan](https://github.com/steelbrain/metal2vulkan) (both with omvm's patches), into `/usr/lib/qemu-vmapple`. A second QEMU built from the same tree with omvm's `contrib/apple-services/` patches goes to `/usr/lib/omvm-apple-services/qemu-system-aarch64`. Nothing is installed in `/usr/bin`, so it never shadows `qemu-system-aarch64`.

Every source is pinned to a commit, including the three meson wraps configure resolves (keycodemapdb, berkeley-softfloat-3, berkeley-testfloat-3, at the revisions in qemu's `subprojects/*.wrap`), and `--disable-download` fails on any other. reims-vgpu builds with `-C target-cpu=apple-m1`, the M1/M2 floor.

## Updates

The recipe is not synced (`"sync": false`). It builds four repositories that move together, steelbrain's QEMU fork, reims-vgpu and metal2vulkan, and omvm's patches for all three, so no single upstream watch can move it: a new QEMU, reims-vgpu or metal2vulkan commit is only usable once omvm's patches are rebased onto it. Each update is a reviewed pin.

`_omvm_pins` records the `pkgver-pkgrel` each `_omvm_commit` was built at. When `_omvm_commit` moves, bump `pkgrel` and add the pair. Run `bash test.sh` to check the version history.
