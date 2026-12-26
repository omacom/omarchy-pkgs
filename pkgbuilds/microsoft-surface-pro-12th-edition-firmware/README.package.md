# microsoft-surface-pro-12th-edition-firmware

Audio DSP, compute DSP and video firmware for the Microsoft Surface Pro 12th Edition, from Microsoft's Windows driver download and Qualcomm's official ARM64 Windows Adreno Graphics Driver.

The DSP firmware only runs if Microsoft signed it for this board, and the video firmware (`qcvss8480.mbn`) is Qualcomm production-signed (`oem_id=0`) for Glymur and Mahua, so linux-firmware cannot carry them until Microsoft or Qualcomm submits them. The package holds no firmware itself. Its recipe downloads the driver packages below when the package is built, unpacks them without running anything, checks each file against its SHA-256 and compresses the kernel firmware with xz.

`qcvss8480.mbn` comes from Qualcomm's Adreno driver `v2026.10.1` (`vfw-3.6:rel0048`) rather than Microsoft's `26.091.14453.0` MSI because the older Jan 2026 firmware in Microsoft's MSI swaps `EFUSE_MONITOR` bits 27 and 28 during `HFI_CMD_INIT`, causing VCODEC core 0 to be rejected on single-VCODEC Mahua silicon.

## Source

- [Surface Pro 12th Edition with Snapdragon](https://download.microsoft.com/download/85364b00-7e11-4a77-8115-bfcece673d91/SurfacePro12withSnapdragon_Win11_28000_26.091.14453.0.msi), 690 MB, SHA-256 `a35da2faa0af7c05b701ac9b451b70c335d8795b025427da082739b665d2a51a`, checked 2026-11-14. The link changes with every version, and [the download page](https://www.microsoft.com/en-us/download/details.aspx?id=108706) lists the current one.
- [Qualcomm Adreno Windows Graphics Driver v2026.10.1](https://softwarecenter.qualcomm.com/api/download/software/tools/Windows_Graphics_Driver/Windows/ARM64/2026.10.1/Qualcomm_Adreno_Driver-v2026.10.1.zip), 502 MB, SHA-256 `da37fef398373ffd797a3c15235324896fdd93224d4252e330cf302fa6399910`, checked 2026-12-08.

## Files

| File | SHA-256 | From |
| --- | --- | --- |
| `qcom/glymur/microsoft/surface-pro-12th-edition/adsp_dtbs.elf` | `03a76a8d9ed13cd904530880d7122f16cb81b63829c455e4af09d86ed69b3fe9` | Surface Pro 12th Edition with Snapdragon, `SurfaceUpdate/proextadsp8480/adsp_dtbs.elf` |
| `qcom/glymur/microsoft/surface-pro-12th-edition/adspr.jsn` | `e9ba7199626b0c03f2ec02822d744f678ad567fe0625a28fe5f5908b7281e9db` | Surface Pro 12th Edition with Snapdragon, `SurfaceUpdate/proextadsp8480/adspr.jsn` |
| `qcom/glymur/microsoft/surface-pro-12th-edition/adsps.jsn` | `19b1396b5e2c0d14fb8a4eb8e47181df7f62989f4af519b439cf0ee45a46f76e` | Surface Pro 12th Edition with Snapdragon, `SurfaceUpdate/proextadsp8480/adsps.jsn` |
| `qcom/glymur/microsoft/surface-pro-12th-edition/adspua.jsn` | `d65dc1aedce2c1131da8ffaed7dcffc05cc9c58da491e0c39acb2ac5b3f4bc1d` | Surface Pro 12th Edition with Snapdragon, `SurfaceUpdate/proextadsp8480/adspua.jsn` |
| `qcom/glymur/microsoft/surface-pro-12th-edition/cdsp_dtbs.elf` | `dfd345ab5ee9dba7fc7d717a35a3b9bb96f195a1d2cde18af41be1945d8599db` | Surface Pro 12th Edition with Snapdragon, `SurfaceUpdate/qcnspmcdm8480/cdsp_dtbs.elf` |
| `qcom/glymur/microsoft/surface-pro-12th-edition/qcadsp8480.mbn` | `f2d6dcb59218dbc1bf599af157f1de59ae04c8f1b0ac090f1f775c5f5631d351` | Surface Pro 12th Edition with Snapdragon, `SurfaceUpdate/proextadsp8480/qcadsp8480.mbn` |
| `qcom/glymur/microsoft/surface-pro-12th-edition/qccdsp8480.mbn` | `2798125b8458d47b4e1adbd3ae2451fdb20ee6add9ea4dc6211c96d96210a2b9` | Surface Pro 12th Edition with Snapdragon, `SurfaceUpdate/qcnspmcdm8480/qccdsp8480.mbn` |
| `qcom/glymur/microsoft/surface-pro-12th-edition/qcvss8480.mbn` | `f6f275d4dcb47a9da73270234bbeb8d289c7d95c3106bc33619d62cc72186b34` | Qualcomm Adreno Windows Graphics Driver v2026.10.1, `Qualcomm_Adreno_Driver-v2026.10.1.exe!/qcdx8480/qcvss8480.mbn` |

## Compute DSP runtime

FastRPC applications need a shell from the same build as the compute DSP firmware. The recipe takes `fastrpc_shell_3`, `fastrpc_shell_unsigned_3`, `libc++.so.1` and `libc++abi.so.1` from `SurfaceUpdate/qcnspmcdm8480/CDSP` in the Microsoft installer above. It checks their individual hashes and installs them uncompressed in `/usr/share/qcom/glymur/microsoft/surface-pro-12th-edition/dsp/cdsp`.

The FastRPC configuration in `/usr/share/qcom/conf.d` maps both 13-inch Snapdragon X2 panel variants to that directory through the same DSP library path. The [FastRPC package](../fastrpc/README.package.md) supplies the host libraries separately. Applications still need a compatible Hexagon backend.

## How Omarchy installs it

The package provides `qcom-firmware-glymur-microsoft-surface-pro-12th-edition`. Omarchy's `install/hardware/qualcomm/oem-firmware.sh` takes the folders the machine's device tree loads firmware from, as `qcom-firmware-extract --list-missing` prints them, and installs the package that provides each folder's name, so the machine needs no step of its own.

## Retirement

The kernel tries the plain name, then `.zst`, then `.xz`, so once linux-firmware ships the same files, its copies are the ones loaded. The recipe is generated from [the firmware table](https://arewearmyet.com/firmware-sources.json) by [snapdragon-firmware-recipes.py](https://github.com/birkskyum/arewearmyet/blob/main/scripts/snapdragon-firmware-recipes.py), which leaves out what linux-firmware ships and says when nothing is left. Before retiring this package, also check that a replacement supplies the matching CDSP runtime and model mapping.
