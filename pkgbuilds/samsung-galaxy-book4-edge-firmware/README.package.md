# samsung-galaxy-book4-edge-firmware

Audio DSP, compute DSP, GPU and video firmware for the Samsung Galaxy Book4 Edge, from Samsung's own Windows driver download.

The firmware only runs if Samsung signed it for this board, so linux-firmware cannot carry it until Samsung submits it. The recipe holds no firmware itself. It downloads the driver package below when the package is built, unpacks it without running anything, checks every file against the SHA-256 it was matched to and installs it under the name the device tree asks for, compressed with xz.

## Source

- [Windows Driver Pack](https://downloadcenter.samsung.com/content/DR/202411/20241106081449539/BASW-A4231A01_1063.zip), 499 MB, SHA-256 `f8694548a45d46b1c07eb0dc3dbfea0d58c532f300c84dc4906815a63875c6b9`, checked 2026-11-02.

## Files

| File | SHA-256 | From |
| --- | --- | --- |
| `qcom/x1e80100/SAMSUNG/galaxy-book4-edge/adsp_dtbs.elf` | `d1e1c65ef72248c9bc5beab16594340340dde34331406d19cf96c6690e0c3582` | Windows Driver Pack, `Chipset/qcsubsys_ext_adsp_ss8380/adsp_dtbs.elf` |
| `qcom/x1e80100/SAMSUNG/galaxy-book4-edge/cdsp_dtbs.elf` | `b8d18cbc6d955721bb73efa732c66f4d7978554f6a5e699f131c6bd35fa1fcbd` | Windows Driver Pack, `Chipset/qcsubsys_ext_cdsp8380/cdsp_dtbs.elf` |
| `qcom/x1e80100/SAMSUNG/galaxy-book4-edge/qcadsp8380.mbn` | `99155b4cb309dc3d873a4fd617c0da12161f6c6d25a07b35ff47f95342ec5b64` | Windows Driver Pack, `Chipset/qcsubsys_ext_adsp_ss8380/qcadsp8380.mbn` |
| `qcom/x1e80100/SAMSUNG/galaxy-book4-edge/qccdsp8380.mbn` | `4c1a9028ff3c8eb942a2cf5a7c8ed13182098ea022f1bd9f31f728c0b1d453de` | Windows Driver Pack, `Chipset/qcsubsys_ext_cdsp8380/qccdsp8380.mbn` |
| `qcom/x1e80100/SAMSUNG/galaxy-book4-edge/qcdxkmsuc8380.mbn` | `a3a75134e11f2d4eed88288c38f533cc66a3a5f8e13d2317238d79acb9417cd3` | Windows Driver Pack, `Graphics/qcdx8380_ss/qcdxkmsuc8380.mbn` |
| `qcom/x1e80100/SAMSUNG/galaxy-book4-edge/qcvss8380.mbn` | `ca1f8f001510279b03311f955e0bdfa46f6453df789203092cb4aa79a6ea4b90` | Windows Driver Pack, `Graphics/qcdx8380_ss/qcvss8380.mbn` |

## How Omarchy installs it

The package provides `qcom-firmware-x1e80100-samsung-galaxy-book4-edge`. Omarchy's `install/hardware/qualcomm/oem-firmware.sh` takes the folders the machine's device tree loads firmware from, as `qcom-firmware-extract --list-missing` prints them, and installs the package that provides each folder's name, so the machine needs no step of its own.

## Retirement

The kernel tries the plain name, then `.zst`, then `.xz`, so once linux-firmware ships the same files, its copies are the ones loaded. The recipe is generated from [the firmware table](https://arewearmyet.com/firmware-sources.json) by [snapdragon-firmware-recipes.py](https://github.com/birkskyum/arewearmyet/blob/main/scripts/snapdragon-firmware-recipes.py), which leaves out what linux-firmware ships and says when nothing is left. Drop the package then.
