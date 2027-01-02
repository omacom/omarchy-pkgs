# iio-sensor-proxy (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/iio-sensor-proxy` (`3.9-1` -> `3.9-1.1`) exposing ambient light correlated colour temperature (`in_colortemp_input` in Kelvin, exported by Apple Silicon AOP ALS drivers in `linux-aurora`) through the read-only `ColorTemperature` D-Bus property on `net.hadess.SensorProxy`. `x86_64` stays on Arch's official `extra/iio-sensor-proxy`.

## Patches carried

1. `0001-light-report-ambient-colour-temperature.patch`:
   - Adds `color_temperature` (Kelvin, `0` when unsupported/unreadable) to `LightReadings` and zero-initializes `LightReadings` in all light drivers (`drv-fake-light`, `drv-hwmon-light`, `drv-iio-buffer-light`, `drv-iio-poll-light`, `drv-ssc-light`).
   - Reads the documented processed sysfs channel `in_colortemp_input` in both `drv-iio-poll-light` (`iio-poll-als`) and `drv-iio-buffer-light` (`iio-buffer-als`) via shared helpers in `utils.c`, rejecting non-positive, non-finite, out-of-range (`ERANGE`), or trailing-garbage values as `0.0`.
   - Exposes `ColorTemperature` (`d`, read-only) on `net.hadess.SensorProxy` with its own `PROP_LIGHT_COLOR_TEMPERATURE` mask so colour-only updates emit `PropertiesChanged` for `ColorTemperature` without falsely re-emitting `LightLevel` or `LightLevelUnit`, and resets `previous_color_temperature` to `0.0` when the light sensor is hot-removed.
   - Adds umockdev D-Bus integration tests covering `ColorTemperature` reporting on both polled and buffered IIO light sensors, isolated `PropertiesChanged` signals for colour-only and illuminance-only updates, malformed/overflow/zero reads, and hot-remove reset.

## Non-Apple aarch64 impact

- Sensors without processed `in_colortemp_input` (including Qualcomm SSC, hwmon, illuminance-only IIO sensors, and raw-channel drivers such as `hid-sensor-als` that expose `in_colortemp_raw` rather than `in_colortemp_input`) report `ColorTemperature = 0.0` with no extra sysfs reads during polling.
- Any IIO light sensor exposing processed `in_colortemp_input` (polled `iio-poll-als` such as Apple Silicon AOP ALS, or buffered `iio-buffer-als` carrying a processed `in_colortemp_input` attribute) reports Kelvin colour temperature over D-Bus.
- Existing `HasAmbientLight`, `LightLevel`, and `LightLevelUnit` D-Bus properties and `monitor-sensor` output remain unchanged (colour-only updates do not trigger `LightLevel` notifications).
- `provides=()`, `conflicts=()`, and `replaces=()` match Arch Linux ARM `extra/iio-sensor-proxy` (all empty).

## Retirement

Retire this shadow once upstream `iio-sensor-proxy` and Arch Linux ARM's `extra/iio-sensor-proxy` ship the `ColorTemperature` D-Bus property:

1. Verify `extra/iio-sensor-proxy` on `edge`, `rc`, and `stable` `aarch64` snapshots carries `ColorTemperature` support and strictly outranks the highest `iio-sensor-proxy` version published by Omarchy across all channels (`vercmp "$alarm_ver" "$omarchy_highest_ver" > 0`, accounting for any `sync-rebuilds` bumps). If Omarchy's version is still equal or newer, wait for the next Arch Linux ARM `extra/iio-sensor-proxy` release/rebuild before retiring so `pacman -Syu` migrates users back cleanly.
2. Remove `pkgbuilds/iio-sensor-proxy`, its `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `iio-sensor-proxy` from the Omarchy `aarch64` channels.
