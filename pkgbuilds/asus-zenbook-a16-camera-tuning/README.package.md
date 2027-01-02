# asus-zenbook-a16-camera-tuning

Colour tuning for the ASUS Zenbook A16 (UX3607OA) front camera (OmniVision OV02C10) under libcamera's software ISP. Without it, the soft ISP falls back to an identity colour matrix with no lens shading, leaving skin tones muted and flat.

## What it is

Windows tunes the camera with a Qualcomm Chromatix file, `com.qti.tuned.ov02c10.bin`, inside ASUS's Qualcomm board support package for the UX3607OA (`SOCPackage_forWebSite_Qualcomm_Z_V1.314.4500.0_53534.exe`). The build unpacks that single file without running anything, checks it against its SHA-256, and `extract-camera-tuning.py` turns three of its tables into libcamera tuning files:

- **Black level** (`demuxblklevel14_ife_v2`, symbol `730`): scaled from Windows' 14 bits to libcamera's 16-bit scale.
- **Colour correction** (`cc13_ipe_v2`, symbol `10793`): the four distinct matrices from ASUS's preview/video feature-override table in ordinary indoor light (lux 280–330), across the 2450 K, 3050 K, 4000 K, and 5700 K colour temperature bands (selected over default IPE tree `1123` because `10793` keeps monotonic, balanced matrices across all four bands including 2450 K).
- **Lens shading** (`lsc41_ife_v2`, symbol `808`): the gains Windows uses in dim light (lux 400–1000) for its three colour temperature bands (2800 K, 4000 K, 6500 K), resampled from Windows' 17 × 13 grid to libcamera's 17 × 17. Red and blue are scaled to the same mean as green, since the soft ISP measures white balance before it corrects shading. The bright-light tables correct the corners harder and amplify more noise than the soft ISP removes.

The files are installed as `/usr/share/asus-zenbook-a16-camera-tuning/ipa/simple/ov02c10.yaml` (libcamera up to 0.7, without lens shading, which it lacks) and `ipa/softisp/ov02c10.yaml` (libcamera 0.8). Nothing reads them by default, so installing this package alone leaves them inactive until the planned camera relay update switches `v4l2-relayd@zenbook-a16.service` from `/usr/share/asus-zenbook-a16-support/libcamera/ipa` (or a local override sets `LIBCAMERA_IPA_CONFIG_PATH=/usr/share/asus-zenbook-a16-camera-tuning/ipa`), keeping other OV02C10 machines on libcamera's own tuning.

The build checks the SHA-256 of both generated YAML files as a tripwire so an upstream driver change cannot silently alter the camera's colour calibration.

## Retirement

Drop once libcamera ships a tuning for this camera, or a soft ISP calibration of its own replaces this one.

## Licences

- `extract-camera-tuning.py` and the packaging: MIT.
- The values in the tuning files come from ASUS's Windows driver download (`LicenseRef-proprietary`). The package recipe holds none of them, only which tables to take: they are read from the download at build time.

The MIT licence text is installed under `/usr/share/licenses/asus-zenbook-a16-camera-tuning/`.
