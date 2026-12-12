# microsoft-surface-laptop-8-sensors

Ambient light sensor support for the Microsoft Surface Laptop 8 (13.8-inch, Snapdragon X2 Elite). The sensor is run by the Qualcomm sensor core on the audio DSP (ADSP), which brings it up only after the host has served Microsoft's sensor configuration and a writable registry:

```
tcs3430 -> sensor core on the ADSP <- hexagonrpcd (serves config and registry)
        -> QRTR/QMI -> stock libssc -> iio-sensor-proxy -> desktop auto-brightness
```

Without that, the sensor core answers on QRTR but exposes no registry or ambient light sensor.

## Contents

- `hexagonrpcd` and `libhexagonrpc` from `linux-msm/hexagonrpc`, pinned, with the Surface Pro 11 package's patch that lets the daemon write the registry the DSP generates (on other Snapdragon platforms, refusing registry writes is documented in `linux-msm/hexagonrpc` issue 29 to abort the sensor process and crash the ADSP; not reproduced unpatched on this laptop). Installed privately under `/usr/lib/surface-laptop-8-sensors/`.
- Microsoft's sensor configuration under `/usr/share/microsoft-surface-laptop-8-sensors/`, taken at build time from the Windows driver download that `microsoft-surface-laptop-8-firmware` also unpacks, and checked against a SHA-256 manifest.
- `surface-laptop-8-sensors-setup.service` (`Type=oneshot`) and `surface-laptop-8-sensors-setup`, which build `/var/lib/surface-laptop-8-sensors/root` with the packaged configuration, board identifiers, and the running system's SoC ID and revision (the values in the Windows package belong to another SoC). Separating setup from the daemon ensures `/var/lib/surface-laptop-8-sensors/root/sensors/persist` exists before systemd applies `ReadWritePaths=` to the sandboxed daemon.
- `surface-laptop-8-sensors.service`, which runs `hexagonrpcd` sandboxed against `/var/lib/surface-laptop-8-sensors/root`, gated on `microsoft,surface-laptop-8-13p8` and ordered `Before=iio-sensor-proxy.service`. Unlike the Surface Pro 11 (which needs a patched `libssc` reading `color`), the Surface Laptop 8's `amsAG tcs3430` reports illuminance on the standard `ambient_light` data type (`color` reports `0.00` lux), so the system's stock `libssc` works unmodified and no `iio-sensor-proxy` drop-in is needed.
- A systemd-sleep hook (`surface-laptop-8-sensors-sleep`) that stops `iio-sensor-proxy` across suspend and restarts it on resume when `surface-laptop-8-sensors.service` is enabled on `microsoft,surface-laptop-8-13p8`.

## The secure FastRPC node

Snapdragon X2 device trees do not mark the ADSP's FastRPC node `qcom,non-secure-domain`, so the kernel creates `/dev/fastrpc-adsp-secure` (root only) and no `/dev/fastrpc-adsp`. The service attaches to the secure node. For the sensor process (`FASTRPC_IOCTL_INIT_ATTACH_SNS`) the kernel treats both node names the same; only creating a new DSP process checks `is_session_rejected()`. `iio-sensor-proxy`'s udev rule matches `fastrpc-adsp*`, which tags the secure node for systemd so the service starts when the ADSP appears.

## Setup, validation, and removal

Enable the service and perform a full power cycle (`systemctl poweroff`, then power on — a warm attach after boot initializes the registry, while probing physical sensors happens during ADSP startup):

```sh
sudo systemctl enable surface-laptop-8-sensors.service
systemctl poweroff
```

After booting back up:

```sh
systemctl is-active iio-sensor-proxy.service
busctl get-property net.hadess.SensorProxy /net/hadess/SensorProxy net.hadess.SensorProxy HasAmbientLight
monitor-sensor --light
```

`monitor-sensor --light` should track changes between a covered sensor and a bright light both after cold boot and after `s2idle` suspend/resume.

To remove cleanly (disable the service first, then remove the package; remove `/var/lib/surface-laptop-8-sensors` only if you also want to discard the DSP-generated registry):

```sh
sudo systemctl disable --now surface-laptop-8-sensors.service
sudo pacman -Rns microsoft-surface-laptop-8-sensors
sudo rm -rf /var/lib/surface-laptop-8-sensors
```

### Known daemon exit note

On cold boot, after serving the configuration and registry, the ADSP invokes method `36` (scalar `1f050100`, consistent with `apps_std_fopen_with_env_fd` in Qualcomm's `qualcomm/fastrpc` `idl/apps_std.idl`, though the daemon log does not record the interface handle or prove every sensor probe completed beforehand). Because the pinned `hexagonrpcd` (`apps_std.def` ends at method `33`, `frename`) does not implement method `36`, `hexagonrpcd/listener.c` logs `Unsupported method: 36 (1f050100)` and returns `1`, breaking out of the listener loop without sending a reply to the DSP, and `rpcd.c` discards that error and exits `0` (`Deactivated successfully`, roughly `1.1 s` after service start). Because the process exits `0`, `Restart=on-failure` does not engage (systemd's `StartLimit*` still counts starts regardless of exit status) and the daemon is no longer running after that point, so any later DSP registry writes would not be persisted. The ADSP does not crash or restart, and the probed sensors remain available over QRTR/QMI across runtime and `s2idle` suspend/resume.

## Not included

- Motion sensors (`accel`, `gyro`, `mag`): none are published on the ADSP (`0 UID(s)` after cold boot on the 13.8-inch Laptop 8, even though the shared Windows sensor bundle generates `ak991x` and `lsm6dsv` registry entries).
- The 15-inch model (`microsoft,surface-laptop-8-15`): untested and excluded by `ConditionFirmware=device-tree-compatible(microsoft,surface-laptop-8-13p8)` in the units and `/proc/device-tree/compatible` checks in the scripts.
- Coexistence note: `dell-xps-13-9345-sensors` and `microsoft-surface-pro-11-sensors` ship `iio-sensor-proxy` drop-ins that set `LD_LIBRARY_PATH` unconditionally; do not co-install them on this machine, as the Surface Pro 11 `libssc` reads `color` (which reports `0.00` lux here).

## Retirement

Drop once `hexagonrpc` is packaged upstream with registry write support and the sensor configuration is supplied elsewhere.

## Licences

- `hexagonrpc`: GPL-3.0-or-later.
- The files under `/usr/share/microsoft-surface-laptop-8-sensors/` come from Microsoft's Windows driver download (`LicenseRef-proprietary`). The recipe holds none of them.
