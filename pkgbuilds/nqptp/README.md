# nqptp (aarch64 shadow)

`aarch64`-only rebuild of Arch Linux ARM's `extra/nqptp` (`1.2.8-1` -> `1.2.8-1.1`) with Aurora's idle-wakeup fix. `x86_64` remains on Arch's official `extra/nqptp`.

Version `1.2.8` is intentionally held (`"sync": false`) because Arch Linux ARM's `shairport-sync 5.0.4` reads `nqptp`'s shared memory interface `smi10`, which `nqptp 1.2.9` replaced with `smi11`.

## Patch carried

- `nqptp-1.2.8-idle-wakeups.patch`:
  - Upstream `nqptp 1.2.8` calls `select()` with a fixed 10 ms timeout on a `SCHED_FIFO` thread, causing ~100 real-time wakeups per second while idle even with no AirPlay 2 session active (driving `schedutil` frequency ramps and costing 0.3–1.4 W at idle on Apple Silicon Macs).
  - Replaces the fixed 10 ms timeout with `NULL` (blocking until a PTP or control packet arrives) whenever `clock_awaiting_awakening()` reports no silent clock awaiting `broadcasting_task()` (`announcements_without_followups == 3 && follow_up_number == 0`), and uses the remaining time to `timed_tasks[0].trigger_time` (rounded up to whole microseconds to avoid a 0 us spin on sub-microsecond remainders) only while a clock awaits awakening.

## Non-Apple aarch64 impact

- Reduces idle real-time timer wakeups from ~100/s to 0/s on every `aarch64` host running `nqptp` without changing PTP packet handling or `smi10` shared-memory compatibility.
- Installed paths, `nqptp.service`, and `sysusers.d/nqptp.conf` match Arch Linux ARM `extra/nqptp`; the `/usr/bin/nqptp` binary carries the idle-wakeup patch, `pkgrel` is `1.1`, and `glibc` is declared explicitly in `depends`.

## Retirement

Retire this shadow once upstream `nqptp` and Arch Linux ARM's `extra/nqptp` ship an equivalent idle-wakeup fix (and `shairport-sync` matches the corresponding shared memory interface):

1. Verify `extra/nqptp` on `edge`, `rc`, and `stable` `aarch64` snapshots carries the blocking `select()` idle fix and strictly outranks the highest `nqptp` version published by Omarchy across all channels (`(( $(vercmp "$alarm_ver" "$omarchy_highest_ver") > 0 ))`).
2. Remove `pkgbuilds/nqptp`, its `release/shadowed-packages.txt`, `release/owners.json`, `.greptile/files.json`, and `docs/upstream-sources.md` entries, and unpublish `nqptp` from the Omarchy `aarch64` channels.
