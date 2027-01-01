# fprintd (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/fprintd` (`1.94.5-2` -> `1.94.5-2.1`) carrying Aurora's Apple Silicon Touch ID hardening patches. `x86_64` remains on Arch's official `extra/fprintd`.

## Patches carried

1. `0001-preserve-print-on-device-delete-failure.patch`:
   - Resolves the Unix account before `apple-sep` enrolment can touch the SEP, skips `fp_device_clear_storage_sync()` and skips deleting unknown on-device prints during pre-enrolment `IDENTIFY` on `apple-sep` (protecting Touch ID prints enrolled by macOS or another OS while keeping `IDENTIFY`, `num-enroll-stages`, and re-enrolment of an existing finger aligned with Omarchy's enrolment helpers).
   - Scopes host-record retention on failed device deletion strictly to `apple-sep` and tracks it per finger: fingers deleted before a disconnect are removed locally, `FP_DEVICE_ERROR_DATA_NOT_FOUND` (`ENOENT`, already missing from SEP) cleans up the stale host record, and non-`apple-sep` readers keep upstream host-record revocation unchanged.
2. `0002-report-lockout-and-fall-back-to-the-password.patch`:
   - Maps `FP_DEVICE_ERROR_LOCKED_OUT` to `verify-lockout` and has `pam_fprintd` report `"Too many failed fingerprint attempts. Use your password."` and return `PAM_AUTHINFO_UNAVAIL` immediately so PAM falls back straight to password authentication.
3. `0003-say-why-the-reader-needs-the-password.patch`:
   - Maps `FP_DEVICE_ERROR_PASSWORD_REQUIRED_AFTER_BOOT` and `FP_DEVICE_ERROR_PASSWORD_REQUIRED` to `verify-password-required-after-boot` and `verify-password-required` with distinct PAM messages (`"Your password is required to enable Touch ID."` / `"Your password is required to use Touch ID."`) and immediate `PAM_AUTHINFO_UNAVAIL` fallback.
4. `0004-dont-ask-for-a-finger-the-reader-will-not-take.patch`:
   - Looks up `fp_device_get_password_required()` at runtime via `g_module_symbol()` and suppresses `VerifyFingerSelected` when the reader refuses matching until a password is entered. Falls back transparently when running against a `libfprint` without that symbol.
5. `0005-opt-in-polkit-fingerprint-cancellation.patch`:
   - Adds the opt-in `polkit-password-switch` PAM module option (disabled unless explicitly configured on `polkit-1`) bound to `SO_PEERCRED` and `SO_PEERPIDFD`, together with `<allow own_prefix="net.reactivated.Fprint.PasswordSwitch.Agent"/>` in `/usr/share/dbus-1/system.d/net.reactivated.Fprint.conf` so a compatible socket-based polkit agent can own `net.reactivated.Fprint.PasswordSwitch.Agent.p<PID>` on the system bus and emit `UsePassword` to cancel an active scan.
   - Enabling `polkit-password-switch` in `/etc/pam.d/polkit-1` alone does not show a password-switch button: the active polkit agent must also connect its PAM helper over a Unix socket (pipe-based helpers cannot pass `SO_PEERCRED`/`SO_PEERPIDFD`), own `net.reactivated.Fprint.PasswordSwitch.Agent.p<PID>` on the system bus, and consume `fprintd:password-switch:<token>`. On Omarchy's stock polkit setup without such an agent and PAM option, the feature stays dormant.
6. `0006-aurora-report-data-full-without-garbage-collection.patch`:
   - Prevents `fprintd` from running storage garbage collection (`try_delete_print`) on `FP_DEVICE_ERROR_DATA_FULL` for `apple-sep` (protecting Touch ID prints enrolled by macOS or another OS sharing the Secure Enclave), rolls back a freshly enrolled `apple-sep` print if saving to `/var/lib/fprint` fails so the SEP slot is not orphaned, and prints an explicit removal hint in `fprintd-enroll`.

## Compatibility and non-Apple aarch64 impact

- Fully backward-compatible with Omarchy's current `libfprint-git` (`1:1.94.100.r10.g6f9479c-7`): patches `0001`, `0005`, and `0006` take effect immediately, while `0002`–`0004` stay dormant until `libfprint-git` enables the matching `LOCKED_OUT` / `PASSWORD_REQUIRED` / `fp_device_get_password_required()` ABI additions. Shipping `0006` here also unblocks enabling `DATA_FULL` in `libfprint-git`.
- `makedepends` includes `libfprint-git` so clean builds compile against Omarchy's `libfprint-git` (matching `rebuild_on` in `.omarchy/package.json` and `gate_rebuild_abi`), while `package()` emits the standard runtime dependencies `libfprint` and `libfprint-2.so` so `libfprint-git`, vendor TOD forks, and stock `libfprint` all satisfy installation cleanly.
- Non-`apple-sep` fingerprint readers keep standard enrolment, duplicate detection, deletion revocation, and `DATA_FULL` garbage collection unchanged.
- `polkit-password-switch` is opt-in and inactive on default PAM configs and stock Omarchy polkit setups.
- `provides=()`, `conflicts=()`, `replaces=()`, `groups=('fprint')`, and runtime `depends=()` match Arch Linux ARM `extra/fprintd`.

## Retirement

Retire this shadow once upstream `fprintd` and Arch Linux ARM's `extra/fprintd` carry equivalent Apple SEP enrolment/storage protection and lockout/password-required verification handling:

1. Verify `extra/fprintd` on `edge`, `rc`, and `stable` `aarch64` snapshots carries the fixes and strictly outranks the highest `fprintd` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`).
2. Remove `pkgbuilds/fprintd`, its `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `fprintd` from the Omarchy `aarch64` channels.
