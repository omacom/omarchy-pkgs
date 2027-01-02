# networkmanager (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/networkmanager` (`1.58.1-3` -> `1.58.1-3.1`) carrying Aurora's Wake-on-LAN/WLAN resume retention and `iwd` backend fixes plus upstream `nm-1-58` DHCP security fixes. `x86_64` remains on Arch's official `extra/networkmanager`.

Only the `networkmanager` daemon package is shadowed. `libnm`, `nm-cloud-setup`, and `networkmanager-docs` stay on Arch Linux ARM's packages (the split files moved aside by `_pick` are not packaged, and no package pins `networkmanager` to an exact `pkgver-pkgrel`).

## Patches carried

1. `0001-libnm-glib-aux-rename-_s1-variable-to-avoid-shadowing.patch`:
   - Upstream MR 2548 (`4a227897`), matching Arch Linux `1.58.1-3`, fixing test variable shadowing with newer GLib.
2. `0002-n-dhcp4-probe-only-raise-lease-events-once-the-lease-is-valid.patch`:
   - Upstream `nm-1-58` (`aa781b38`, CVE-2026-132787, NetworkManager#2062): create and validate the DHCPv4 lease before raising OFFER/GRANTED/EXTENDED events so malformed lease options cannot dereference a NULL lease. Drop with `1.58.2`.
3. `0003-dhcp-fix-use-after-free-after-repeated-DHCPv6-leases-with-DAD-pending.patch`:
   - Upstream `nm-1-58` (`77b4c016`, CVE-2026-135229, NetworkManager#2065): clear any pending IPv6 DAD timeout source before arming a new one or resetting DAD wait. Drop with `1.58.2`.
4. `0101-manager-keep-wake-on-lan-devices-that-are-still-activated-after-wake.patch`:
   - Keeps a Wake-on-LAN/WLAN device that is still `NM_DEVICE_STATE_ACTIVATED` and managed (`nm_device_get_managed(device, FALSE)`) on resume instead of tearing it down to `UNMANAGED` and forcing a full re-association, refreshes dynamic IP configuration (including sending fresh IPv6 Router Solicitations via `nm_ndisc_solicit()` in `nm_device_update_dynamic_ip_setup()`), and immediately restarts IPv4/IPv6 connectivity checks (`nm_device_check_connectivity_update_interval()`). Devices whose link dropped or that became unmanaged during sleep follow the existing teardown/reconnect path.
5. `0102-iwd-wait-for-the-first-scan-instead-of-failing-an-activation.patch`:
   - When an activation is requested before `iwd`'s first scan has listed the network (for example immediately after boot, resume, or `iwd` restart), requests a scan and postpones stage-1 prepare for up to 15 seconds until a compatible AP appears, instead of failing immediately with `No reason given`. Clears wait timers and deadline whenever the device leaves `NM_DEVICE_STATE_PREPARE` (in `device_state_changed()`, `cleanup_association_attempt()`, and `dispose()`), retries `Station.Scan` on a 1 s timer if a scan fails or completes without finding the AP (even when `iwd` owns autoconnect), waits while `iwd` `Station.State` is `"disconnecting"` or while `iwd` is already `"connecting"` to the requested target AP (preventing `Network.Connect()` from succeeding prematurely before authentication finishes, while keeping switching out of `"connecting"` to a different network immediate), and transitions to a fresh 30 s settle/authentication window once the requested AP is found while `iwd` is busy so late-starting authentication is not timed out at the 15 s scan deadline. Under `wifi.iwd.autoconnect=true`, defers unsolicited `iwd` autoconnects during the wait without calling `Station.Disconnect()`, skips `Station.Disconnect()` in `deactivate_async()` only when canceling a `PREPARE` scan-wait while `iwd` is already `"disconnected"`/`"disconnecting"` and device autoconnect is not blocked (preventing `iwd` 3.12 from disabling `station->autoconnect` on an idle cancel, while still disconnecting active/in-progress links and explicit device disconnects), preserves an unrelated fallback connection on `SSID_NOT_FOUND` timeout, ignores unsolicited connects during `DEACTIVATING`, and queries live `iwd` `Station.State` when scheduling the cancellable idle fallback assume so back-to-back timeouts still recover IP on a connected fallback AP.
6. `0103-iwd-retry-a-known-network-after-a-failed-connect.patch`:
   - Upstream NetworkManager#2098: treats transient `net.connman.iwd.Failed` during `NM_ACTIVATION_REASON_AUTOCONNECT` to an `iwd` Known Network (when `iwd` did not ask the secret agent and finite autoconnect retries remain: `retries > 1 && retries != NM_AUTOCONNECT_RETRIES_FOREVER`) as `SUPPLICANT_FAILED` rather than `NO_SECRETS`, avoiding permanent autoconnect lockout on transient radio errors while still falling back to `NO_SECRETS` on stale passwords (including `connection.autoconnect-retries=0` infinite retries). Allows zero-timestamp profiles to autoconnect only when `iwd`'s `KnownNetwork` reports a non-empty `LastConnectedTime` (previously connected), preventing newly mirrored wrong-password profiles from bypassing the zero-timestamp guard.

## Non-Apple aarch64 impact

- Patches `0002` and `0003` are upstream CVE fixes beneficial on every `aarch64` machine.
- Patch `0101` only affects devices armed for Wake-on-LAN/WLAN that remain `ACTIVATED` across suspend.
- Patches `0102` and `0103` only run inside the `iwd` Wi-Fi backend (`nm-device-iwd.c`); `wpa_supplicant` devices are untouched.
- Installed files, `-D b_lto=false` build configuration, `/etc/NetworkManager/NetworkManager.conf` backup entry, `depends=()`, `provides=()`, `conflicts=()`, and `replaces=()` match Arch Linux ARM `extra/networkmanager`.

## Retirement

Retire this shadow once upstream NetworkManager and Arch Linux ARM's `extra/networkmanager` carry the WoWLAN wake retention, `iwd` scan-wait/retry fixes, and DHCP CVE fixes:

1. Verify `extra/networkmanager` on `edge`, `rc`, and `stable` `aarch64` snapshots carries all six fixes (or their upstream equivalents) and strictly outranks the highest `networkmanager` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`, accounting for any `sync-rebuilds` bumps).
2. Remove `pkgbuilds/networkmanager`, its `docs/upstream-sources.md`, `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `networkmanager` from the Omarchy `aarch64` channels.
