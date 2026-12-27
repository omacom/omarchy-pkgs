# mesa

Arch Linux ARM's `extra/mesa` (`mesa` and `vulkan-freedreno`), rebuilt on `aarch64` with upstream Mesa commit `02d8e720ee76` (MR `!46961`) adding Adreno X2-45 (`0xffff44060020`, 2-slice A8xx) support for Mahua and Kalambo Snapdragon X2 Plus laptops (such as the Microsoft Surface Pro 12th Edition and HP OmniBook X 14-kr1xxx). `[omarchy]` comes before `[extra]` in Omarchy's `pacman.conf`, so `aarch64` machines take this build instead of Arch Linux ARM's `1:26.3.1-3`, while `x86_64` machines stay on Arch's official `extra/mesa`.

All Gallium drivers (`-D gallium-drivers=all`, `-D teflon=true`, `-D video-codecs=all`) and the remaining static Vulkan `drirc.d` files shipped by Arch Linux ARM's `extra/mesa` are preserved so `mesa` matches ALARM's file list file-for-file without breaking non-Qualcomm `aarch64` boards. The other split Vulkan/OpenCL/docs packages from `extra/mesa` have no versioned dependency on `mesa` and continue coming from `[extra]`.

## The patches

1. `0001-panfrost-Fix-types-of-panfrost_vdrm-functions.patch`: carried directly from Arch Linux ARM's `extra/mesa 1:26.3.1-3` for `-D panfrost-virtio=true`.
2. `0002-freedreno-Add-chip-id-support-for-Adreno-X2-45.patch`: backport of upstream Mesa commit `02d8e720ee76` (`MR !46961`, "freedreno: Add chip-id support for Adreno X2-45" by Lakshman Chandu Kondreddy) onto `26.3.1` (dropping `main`-only `gmem_size` and `a8xx_vpc_cache_lg` fields). Without it, Freedreno OpenGL and Turnip Vulkan reject Adreno X2-45 (`0x16544060020` / `0xc144060020`) with `fd_pipe_new2: unsupported GPU id 0x0`.
3. `0003-gallium-util-Key-the-screen-table-on-the-screen-s-own-fd.patch`: fixes a use-after-free when overlapping GBM devices share a screen, which crashed Chromium-based browsers' GPU process with `qcom-va-driver`. Not upstream as of `26.3.3`; keep it across updates until it is.

## Evidence

- Verified bare-metal on Microsoft Surface Pro 13-inch 12th Edition (`Surface_Pro_13in_12th_Ed_Snapdragon_2076`, `X2P-64-100`, `Adreno X2-45`, `0x16544060020`): full `makepkg` build matches Arch Linux ARM's `extra/mesa` and `extra/vulkan-freedreno` file-for-file (only `libgallium-26.3.1-arch1.3.1.so` reflects `pkgrel=3.1`), OpenGL 4.6 / GLES 3.2 (`freedreno`), Vulkan 1.4.363 (`turnip`), Hyprland desktop at `2880x1920@120Hz`, and `s2idle` suspend/resume with zero GPU faults.

## Updates

Updates are reviewed (`"review": true`):

- Check whether the new Arch Linux ARM `extra/mesa` release already includes `02d8e720ee76` (`GPUId(chip_id=0xffff44060020, name="Adreno (TM) X2-45")` in `src/freedreno/common/freedreno_devices.py`). Patches apply with `--fuzz=0`, so surrounding changes fail loudly in `prepare()`.
- `bin/check-shadowed` goes red when Arch Linux ARM's version passes this one; treat that as the prompt to update the carry or retire it.
- Set `pkgrel` to Arch Linux ARM's current `pkgrel` with `.1` after it (`3.1`), so this build outranks ALARM's current build and yields cleanly to ALARM's next build.

## Retiring the carry

Drop this recipe (and remove `mesa` and `vulkan-freedreno` from `release/shadowed-packages.txt`, then run `bin/release-owners`) once Arch Linux ARM ships a `mesa` release containing `02d8e720ee76` and the screen table fix. Deleting the directory is not enough: unpublish `mesa` from `edge`, `rc`, and `stable` via `unpublish.yml` so machines move back to Arch Linux ARM's `[extra]`.
