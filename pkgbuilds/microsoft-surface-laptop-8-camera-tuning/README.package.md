# microsoft-surface-laptop-8-camera-tuning

Colour tuning for the Microsoft Surface Laptop 8's front camera (OmniVision OV02C10) under libcamera's software ISP. Without it the soft ISP has no black level or colour correction for this sensor, and the picture is washed out and grey, with skin tones close to grey.

## What it is

Windows tunes the camera with a Qualcomm Chromatix file, `com.surface.tuned.ffc_MSHW0770.bin`, in Microsoft's driver download for the laptop. The build reads that file from the download, checked against its SHA-256, and `extract-camera-tuning.py` turns three of its tables into libcamera tuning files:

- **Black level**: scaled from Windows' 14 bits to libcamera's 16-bit scale.
- **Colour correction**: the four matrices Windows uses in ordinary indoor light, one per colour temperature band, each at its band's middle.
- **Lens shading**: the gains Windows uses in dim light for its three colour temperature bands, resampled from Windows' 17 × 13 grid to libcamera's 17 × 17. Red and blue are scaled to the same mean as green, since the soft ISP measures white balance before it corrects shading. The bright-light tables correct the corners harder and amplify more noise than the soft ISP removes.

The files are installed as `/usr/share/microsoft-surface-laptop-8-camera-tuning/ipa/simple/ov02c10.yaml` (libcamera up to 0.7, without lens shading, which it lacks) and `ipa/softisp/ov02c10.yaml` (libcamera 0.8). Nothing reads them by default: Omarchy's camera relay passes the directory to libcamera in `LIBCAMERA_IPA_CONFIG_PATH`, so other OV02C10 machines keep libcamera's own tuning.

The build checks the SHA-256 of both files, the ones checked on the 13.8-inch laptop. The 15-inch model's front camera has the same ACPI ID, MSHW0770, so it likely takes the same tuning, but this has not been checked on one.

## Retirement

Drop once libcamera ships a tuning for this camera, or a soft ISP calibration of its own replaces this one.

## Licences

- `extract-camera-tuning.py` and the packaging: MIT.
- The values in the tuning files come from Microsoft's Windows driver download (`LicenseRef-proprietary`). The package recipe holds none of them, only which tables to take: they are read from the download at build time.

Licence texts are installed under `/usr/share/licenses/microsoft-surface-laptop-8-camera-tuning/`.
