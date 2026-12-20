# RecoveryOS / macOS ESP Stage 2 Restore Runbook (Apple Silicon)

**Purpose:** Restore a known-good Stage 2 `aura` / `m1n1` payload (`m1n1/boot.bin` and, on execute-window M4 / A18 Pro / M5 / MacBook Neo Macs, `m1n1/boot-ctxr.bin`) on the Omarchy EFI System Partition (ESP) if an ESP update leaves Omarchy unable to boot.

Btrfs root snapshots do **not** snapshot the FAT32 ESP. Rolling back a root snapshot restores the kernel and initramfs on the Linux partitions, while Stage 2 and its bundled DTBs live on the ESP under `m1n1/`.

---

## Publication Target (Before Ticket 07 Merges)

Publish this runbook in at least one user-visible location before merging the Train 1 PR to `edge`:

1. **Primary user documentation:** `omacom/omarchy-mac-pkgs` — `mac-manual/content/10-boot.md` (cross-linked from `mac-manual/content/03-updates.md` and `mac-manual/content/05-snapshots.md`).
2. **Maintainer / package-repo reference:** `omacom/omarchy-pkgs` — `docs/aurora-esp-recovery-runbook.md`.

---

## Prerequisites & Entry

Boot into either:
- **macOS Recovery (recoveryOS):** Shut down, hold the Power button until *Loading startup options* appears, select **Options**, authenticate if prompted, and open **Utilities → Terminal** (already runs as `root`).
- **Normal macOS:** Boot into macOS and open **Terminal** (prefix `diskutil mount` / `diskutil unmount` / file operations with `sudo` if required by permissions).

> [!NOTE]
> All shell commands below use native macOS / recoveryOS BSD utilities (`diskutil`, `stat -f %z`, `shasum -a 256`, `df -h`, `sync`). Do **not** use GNU-only flags such as `stat -c %s` or `sha256sum` inside recoveryOS.

---

## Step 1: Identify and Mount the Omarchy ESP Partition

1. List internal partitions and locate the ~500 MB `EFI` partition created alongside the Omarchy APFS stub and Linux partitions:

```sh
diskutil list internal
```

Look for a partition with `TYPE` = `EFI` and `SIZE` ≈ `500.0 MB` (commonly `disk0s4` or `disk0s5`; note that `disk0s1` on Apple Silicon is `Apple_APFS_ISC`, not an EFI partition). Set `ESP_DEV` to that identifier (replace `disk0s4` with the exact identifier shown):

```sh
ESP_DEV=/dev/disk0s4
```

2. Mount the ESP (in recoveryOS you are already `root`; in full macOS prefix with `sudo`):

```sh
diskutil mount "$ESP_DEV"
ESP=$(diskutil info "$ESP_DEV" | awk -F': *' '/Mount Point:/{print $2}')
echo "Mounted ESP at: $ESP"
```

3. Confirm you mounted the Omarchy ESP and inspect its `m1n1/` directory and free space:

```sh
ls -la "$ESP/m1n1"
df -h "$ESP"
```

Verify `$ESP/m1n1` contains `boot.bin` (and `boot-ctxr.bin` on execute-window M4 / A18 Pro / M5 / MacBook Neo Macs). If `$ESP/m1n1` does not exist, unmount (`diskutil unmount "$ESP_DEV"`) and check the next `EFI` partition.

---

## Step 2: Choose the Backup Source

Check which backups exist under `$ESP/m1n1/`:

1. **Preferred — Named known-good backups (staged before major stack upgrades):**
   - `boot.bin.aurora11` → restores `boot.bin` (all Apple Silicon Macs)
   - `boot-ctxr.bin.aurora11` → restores `boot-ctxr.bin` (execute-window M4 / A18 Pro / M5 / MacBook Neo Macs)
2. **Fallback — `update-m1n1` automatic 1-deep backups:**
   - `boot.bin.old` → restores `boot.bin`
   - `boot-ctxr.bin.old` → restores `boot-ctxr.bin`

> [!WARNING]
> `update-m1n1` only keeps a **1-deep** `.old` backup (each distinct update overwrites `.old`). If two broken updates ran back-to-back, `.old` may also be bad — prefer the named `.aurora11` backup whenever present.

Check sizes and hashes of the current and backup images before modifying anything:

```sh
for f in \
  boot.bin boot.bin.aurora11 boot.bin.old \
  boot-ctxr.bin boot-ctxr.bin.aurora11 boot-ctxr.bin.old; do
  if [ -f "$ESP/m1n1/$f" ]; then
    printf '%10s bytes  %s\n' "$(stat -f %z "$ESP/m1n1/$f")" "$(shasum -a 256 "$ESP/m1n1/$f")"
  fi
done
```

---

## Step 3: Restore `boot.bin` (All Apple Silicon Macs)

Set `SRC_BOOT` to the chosen backup (`boot.bin.aurora11` preferred, or `boot.bin.old` fallback):

```sh
SRC_BOOT="$ESP/m1n1/boot.bin.aurora11"
# Fallback if no named backup exists:
# SRC_BOOT="$ESP/m1n1/boot.bin.old"

test -s "$SRC_BOOT" || { echo "ERROR: backup missing or empty: $SRC_BOOT"; exit 1; }
```

Copy to a temporary staging file first so a full FAT32 partition never truncates the live `boot.bin`, verify byte size and SHA-256, then atomically replace `boot.bin`:

```sh
rm -f "$ESP/m1n1/boot.bin.restore" "$ESP/m1n1/boot.bin.new"
cp "$SRC_BOOT" "$ESP/m1n1/boot.bin.restore"

SRC_SHA=$(shasum -a 256 "$SRC_BOOT" | awk '{print $1}')
DST_SHA=$(shasum -a 256 "$ESP/m1n1/boot.bin.restore" | awk '{print $1}')
test "$SRC_SHA" = "$DST_SHA" || { echo "ERROR: SHA-256 mismatch!"; rm -f "$ESP/m1n1/boot.bin.restore"; exit 1; }

mv -f "$ESP/m1n1/boot.bin.restore" "$ESP/m1n1/boot.bin"
echo "Restored boot.bin ($(stat -f %z "$ESP/m1n1/boot.bin") bytes, sha256=$DST_SHA)"
```

---

## Step 4: Restore `boot-ctxr.bin` (Execute-Window Macs: M4, A18 Pro / Neo, M5+)

Run this step whenever `$ESP/m1n1/boot-ctxr.bin` exists (or a `boot-ctxr.bin.aurora11` / `boot-ctxr.bin.old` backup exists). Execute-window chips load `m1n1/boot-ctxr.bin` into a hard **16 MiB (`16,777,216` bytes)** slot under `aura`'s Mach-O Stage 1.

Set `SRC_CTXR` to the chosen backup (`boot-ctxr.bin.aurora11` preferred, or `boot-ctxr.bin.old` fallback):

```sh
SRC_CTXR="$ESP/m1n1/boot-ctxr.bin.aurora11"
# Fallback if no named backup exists:
# SRC_CTXR="$ESP/m1n1/boot-ctxr.bin.old"

test -s "$SRC_CTXR" || { echo "ERROR: backup missing or empty: $SRC_CTXR"; exit 1; }

CTXR_SIZE=$(stat -f %z "$SRC_CTXR")
echo "Candidate boot-ctxr.bin size: $CTXR_SIZE bytes (limit: 16777216 bytes)"
test "$CTXR_SIZE" -le 16777216 || { echo "ERROR: exceeds 16 MiB (16777216 B) slot limit!"; exit 1; }
```

Stage, verify size and SHA-256, and atomically move into place:

```sh
rm -f "$ESP/m1n1/boot-ctxr.bin.restore" "$ESP/m1n1/boot-ctxr.bin.new"
cp "$SRC_CTXR" "$ESP/m1n1/boot-ctxr.bin.restore"

SRC_CTXR_SHA=$(shasum -a 256 "$SRC_CTXR" | awk '{print $1}')
DST_CTXR_SHA=$(shasum -a 256 "$ESP/m1n1/boot-ctxr.bin.restore" | awk '{print $1}')
test "$SRC_CTXR_SHA" = "$DST_CTXR_SHA" || { echo "ERROR: SHA-256 mismatch!"; rm -f "$ESP/m1n1/boot-ctxr.bin.restore"; exit 1; }

mv -f "$ESP/m1n1/boot-ctxr.bin.restore" "$ESP/m1n1/boot-ctxr.bin"
echo "Restored boot-ctxr.bin ($(stat -f %z "$ESP/m1n1/boot-ctxr.bin") bytes, sha256=$DST_CTXR_SHA)"
```

*(Note: If the ESP is nearly full and `cp` fails with `No space left on device`, verify `$SRC_BOOT` / `$SRC_CTXR` is readable and non-empty first, remove any stale `.new` temp files or `vendorfw.new`, and retry.)*

---

## Step 5: Final Verification, Sync, Clean Unmount, and Reboot

1. Confirm final on-disk files, byte sizes (including `< 16,777,216` B for `boot-ctxr.bin`), and SHA-256 digests:

```sh
ls -la "$ESP/m1n1"
shasum -a 256 "$ESP/m1n1/boot.bin"
if [ -f "$ESP/m1n1/boot-ctxr.bin" ]; then
  CTXR_FINAL_SIZE=$(stat -f %z "$ESP/m1n1/boot-ctxr.bin")
  echo "boot-ctxr.bin final size: $CTXR_FINAL_SIZE bytes (headroom: $((16777216 - CTXR_FINAL_SIZE)) bytes)"
  test "$CTXR_FINAL_SIZE" -le 16777216 || { echo "ERROR: boot-ctxr.bin exceeds 16 MiB!"; exit 1; }
  shasum -a 256 "$ESP/m1n1/boot-ctxr.bin"
fi
```

2. Flush buffers and cleanly unmount the FAT32 ESP before rebooting (prevents FAT dirty-bit corruption):

```sh
sync
diskutil unmount "$ESP_DEV"
```

3. Reboot back into Omarchy:

```sh
reboot
```

(If macOS is currently the default Startup Disk, hold the Power button during boot to enter Startup Options and select your Omarchy volume.)

---

## Step 6: Post-Recovery Verification Inside Omarchy

Once Omarchy boots:
- Confirm the running kernel and installed `aura` / `linux-aurora` versions: `uname -r && pacman -Q linux-aurora aurora-userpages aura omarchy-mac`.
- If you restored an older ESP payload after rolling back a Btrfs snapshot or downgrading packages, verify `/boot` and ESP consistency before the next `pacman -Syu` (avoid running `update-m1n1` until `linux-aurora` and `aura` match the intended target versions).
