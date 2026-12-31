# iwd (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/iwd` (`3.12-2` -> `3.12-2.1`) adding OWE offload support (`NL80211_EXT_FEATURE_OWE_OFFLOAD`) for FullMAC Wi-Fi adapters whose firmware performs the OWE Diffie-Hellman exchange and 4-way handshake (such as MediaTek MT7932 in `linux-aurora`). `x86_64` stays on Arch's official `extra/iwd`.

## Patches carried

1. `0001-use-network-group-for-unprivileged-access.diff`: Arch Linux D-Bus policy patch switching the `netdev` group to `network`.
2. `0001-rrm-fix-stack-buffer-overflow-in-rrm_report_beacon_r.patch`, `0002-ie-fix-off-by-one-in-HE-Capabilities-Channel-Width-S.patch`, `0003-ft-fix-mde_equal-self-comparison-and-type-mismatch.patch`, `0004-ie-fix-uint8_t-underflow-in-FTE-sub-element-parser.patch`: Arch Linux `extra/iwd 3.12-2` oss-security 2026/08/02 fixes (RRM report buffer bounds check, HE Capabilities Channel Width Set byte-0 read, FT `mde_equal()` comparison fix, and FTE subelement `uint8_t` underflow guard).
3. `0101-linux-update-nl80211.h-for-the-OWE-offload-ext-features.patch`: Syncs `NL80211_EXT_FEATURE_AUTH_AND_DEAUTH_RANDOM_TA` (64), `NL80211_EXT_FEATURE_OWE_OFFLOAD` (65), and `NL80211_EXT_FEATURE_OWE_OFFLOAD_AP` (66) in kernel UAPI order.
4. `0102-netdev-support-OWE-on-FullMAC-devices-that-offload-it.patch`: Adds `CONNECTION_TYPE_OWE_OFFLOAD` for non-SoftMAC devices advertising `NL80211_EXT_FEATURE_OWE_OFFLOAD`, stops PSK from falling through into the OWE case, skips host `owe_sm`/`eapol_sm` creation when offloaded, and reports `NL80211_EXT_FEATURE_OWE_OFFLOAD` in `wiphy_can_offload()`.

## Non-Apple aarch64 impact

- SoftMAC devices (checked first via `wiphy_supports_cmds_auth_assoc()`) and FullMAC devices that do not advertise `NL80211_EXT_FEATURE_OWE_OFFLOAD` (including Broadcom `brcmfmac` and Qualcomm Snapdragon adapters) follow the exact upstream code paths.
- Non-Apple FullMAC Wi-Fi drivers that advertise `NL80211_EXT_FEATURE_OWE_OFFLOAD` gain working OWE connections.
- `provides=()`, `conflicts=()`, and `replaces=()` match Arch Linux ARM `extra/iwd` (all empty).

## Retirement

Retire this shadow once upstream `iwd` and Arch Linux ARM's `extra/iwd` ship `NL80211_EXT_FEATURE_OWE_OFFLOAD` support:

1. Verify `extra/iwd` on `edge`, `rc`, and `stable` `aarch64` snapshots carries `NL80211_EXT_FEATURE_OWE_OFFLOAD` and strictly outranks the highest `iwd` version published by Omarchy across all channels (`vercmp "$alarm_ver" "$omarchy_highest_ver" > 0`, accounting for any `sync-rebuilds` bumps). If Omarchy's version is still equal or newer, wait for the next Arch Linux ARM `extra/iwd` release/rebuild before retiring so `pacman -Syu` migrates users back cleanly.
2. Remove `pkgbuilds/iwd`, its `release/shadowed-packages.txt`, `release/owners.json`, and `.greptile/files.json` entries, and unpublish `iwd` from the Omarchy `aarch64` channels.
