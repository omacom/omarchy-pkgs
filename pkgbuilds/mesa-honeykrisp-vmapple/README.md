# mesa-honeykrisp-vmapple

Mesa's Honeykrisp Vulkan driver with the fixes omvm's macOS guest GPU needs, in a private prefix: two ICDs, `headless/` and `wayland/`, under `/usr/lib/mesa-honeykrisp-vmapple`, never in `/usr/share/vulkan/icd.d`, so the host's Mesa and Vulkan drivers are untouched. `qemu-vmapple` loads it through omvm.

The source is Mesa `26.2.6` (commit `8e87a503`), built with `--wrap-mode=nodownload` so every dependency comes from the system, plus:

- `honeykrisp-vmapple.patch`: two 16-bit varying fixes and omvm's interlock patch.
- `0003-asahi-fail-dma-buf-imports-instead-of-aborting.patch`: an imported dma-buf that cannot get a VA or be bound returns `VK_ERROR_INVALID_EXTERNAL_HANDLE` instead of aborting QEMU.
- `asahi-accept-the-aurora-drm-driver.patch`: accepts the `aurora` DRM driver name of linux-aurora 7.3 as well as `asahi`, so Honeykrisp finds the GPU there.

## Updates

The recipe watches Mesa's release tags and pins `_mesa_commit` to the tag's commit. Updates are reviewed (`"review": true`), as `mesa`'s are: check that the patches still apply and that a macOS guest still draws before marking the PR ready. Like `mesa`, it is rebuilt when `llvm-libs` or `spirv-tools` moves.
