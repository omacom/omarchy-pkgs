# asus-vivobook-16-firmware

Audio DSP, compute DSP, GPU and video firmware for the ASUS Vivobook 16, from ASUS's own Windows driver download.

The firmware only runs if ASUS signed it for this board, so linux-firmware cannot carry it until ASUS submits it. The package holds no firmware itself. Its recipe downloads the driver package below when the package is built, unpacks it without running anything, checks every file against the SHA-256 it was matched to and installs it under the name the device tree asks for, compressed with xz.

## Source

- [X1607QA V1.314.8800.0](https://dlcdnets.asus.com/pub/ASUS/nb/Image/Driver/DriverPackage/50068/SOCPackage_forWebSite_Qualcomm_Z_V1.314.8800.0_50068.exe), 386 MB, SHA-256 `a7a6545923122b71cedb7fefed0131cb6e67a4e0cfd93d7c45df74fcea6fc063`, checked 2026-11-06. The link changes with every version, and [the download page](https://www.asus.com/laptops/for-home/vivobook/asus-vivobook-16-x1607q/helpdesk_download/?model2Name=X1607QA) lists the current one.

## Files

| File | SHA-256 | From |
| --- | --- | --- |
| `qcom/x126100/ASUSTeK/vivobook-16/adsp_dtbs.elf` | `4efd01feefccc344874cc8d4d3600231310d228216fa16a8740ac5fcc5357ced` | X1607QA V1.314.8800.0, `QualcommBSP/Subsystem/qcsubsys_ext_adsp8380/adsp_dtbs.elf` |
| `qcom/x126100/ASUSTeK/vivobook-16/cdsp_dtbs.elf` | `d2e81a2430ec9474aa46558a9568262b7fde3ae31bdc523028306454fb11d3b0` | X1607QA V1.314.8800.0, `QualcommBSP/NPU/qcnspmcdm_ext_cdsp8380/cdsp_dtbs.elf` |
| `qcom/x126100/ASUSTeK/vivobook-16/qcadsp8380.mbn` | `5799e03a04e0f66dfec6a6230abd13dc742e6bb347d509e86d826382749c2b8b` | X1607QA V1.314.8800.0, `QualcommBSP/Subsystem/qcsubsys_ext_adsp8380/qcadsp8380.mbn` |
| `qcom/x126100/ASUSTeK/vivobook-16/qccdsp8380.mbn` | `e7f15a411d59f0aa91cadf3dec0366cd916af240c956731577c53a40d8343e64` | X1607QA V1.314.8800.0, `QualcommBSP/NPU/qcnspmcdm_ext_cdsp8380/qccdsp8380.mbn` |
| `qcom/x126100/ASUSTeK/vivobook-16/qcdxkmsucpurwa.mbn` | `5b8b1ea1de11b9acc74fdd4919aa4aeac924520e4b11cf27782c593640e11e44` | X1607QA V1.314.8800.0, `QualcommBSP/GFX/qcdx8380/qcdxkmsucpurwa.mbn` |
| `qcom/x126100/ASUSTeK/vivobook-16/qcvss8380_pa.mbn` | `c85e552d4ee9e2e60166d658f509307caf879b56ef079696959c5fbcfe44c9fc` | X1607QA V1.314.8800.0, `QualcommBSP/GFX/qcdx8380/qcvss8380_pa.mbn` |

## How Omarchy installs it

The package provides `qcom-firmware-x126100-asustek-vivobook-16`. Omarchy's `install/hardware/qualcomm/oem-firmware.sh` takes the folders the machine's device tree loads firmware from, as `qcom-firmware-extract --list-missing` prints them, and installs the package that provides each folder's name, so the machine needs no step of its own.

## Retirement

The kernel tries the plain name, then `.zst`, then `.xz`, so once linux-firmware ships the same files, its copies are the ones loaded. The recipe is generated from [the firmware table](https://arewearmyet.com/firmware-sources.json) by [snapdragon-firmware-recipes.py](https://github.com/birkskyum/arewearmyet/blob/main/scripts/snapdragon-firmware-recipes.py), which leaves out what linux-firmware ships and says when nothing is left. Drop the package then.
