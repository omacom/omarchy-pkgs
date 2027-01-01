# NVIDIA open kernel modules (DKMS)

NVIDIA's open kernel modules as DKMS sources, for aarch64 and x86_64, with N1x display fixes on ARM. Machines on `linux-omarchy` or `linux-omarchy-eevdf` get these modules prebuilt from their kernel recipe as `linux-omarchy-nvidia-open` or `linux-omarchy-eevdf-nvidia-open` instead; this package is for any other kernel. Based on
[Arch's DKMS recipe](https://gitlab.archlinux.org/archlinux/packaging/packages/nvidia-utils/-/commit/f9ae10b379f8b1d0832ec92bca1c12072aa123e9).
It used to carry Martin Stark's
[NVIDIA PR #1359](https://github.com/NVIDIA/open-gpu-kernel-modules/pull/1359)
as `0001`/`0002`; 615.78.08 has NVIDIA's own version of that DisplayPort
detach fix, so they are gone.

It carries `0003-set-oled-edp-brightness-over-aux.patch`: the GPU
firmware sets an internal panel's brightness as PWM or a VESA eDP level, and
the Dell XPS 16 (N1x)'s eDP 1.5 OLED panel ignores both. nvkms also sets it as
a target luminance, as the kernel's `drm_edp_backlight` helpers do for i915
and amdgpu, but only on eDP 1.5 panels without a PWM input that support
luminance control; everything else stays with the firmware. Keep it until
NVIDIA's driver sets these panels itself.

And `0004-drive-both-displays-of-a-dock-on-one-n1x-usb4-port.patch`: on the
N1x a USB4 port's two DisplayPort IN adapters are two USB-C connectors on one
DP pad-link, each with its own SOR, but the GPU firmware's head routing map
lets a pad-link drive one display only. A dock's second display never lit.
When the firmware rejects a set of displays, nvkms asks again with one USB-C DP
connector per shared pad-link and accepts the set if that passes. Keep it until
NVIDIA's firmware routes both adapters itself.

And `0005-retrain-the-link-after-the-sink-was-unplugged.patch`: when a
DisplayPort monitor came back after an unplug while its head was still
attached, nvkms skipped link training if the link status still read as
trained. Behind a USB4 dock that is every time the dock's DisplayPort tunnel
is rebuilt (the dock is replugged, or the monitor drops out as it wakes), so
the monitor stayed black while the desktop kept it. nvkms now trains the link
again after an unplug. Keep it until NVIDIA's driver does so itself.

And `0006-set-a-mode-afresh-on-a-sink-that-comes-back-through-a-usb4-tunnel.patch`:
the DP library revives the head of a monitor that comes back before the
client noticed it was unplugged. Behind a USB4 dock the DisplayPort tunnel is
new by then and the revived head leaves the monitor black, which happened to
a dock's second monitor whenever the dock was replugged within a few seconds.
On tunnelled links nvkms now reports such a monitor as unplugged until its old
head is shut down, so the client always sets a mode on it afresh.

And `0007-train-a-tunnelled-link-again-when-the-sink-cannot-decode-it.patch`:
behind a USB4 dock, a monitor could come out of standby black at a link that
read as fully trained, while it counted symbol errors on every lane. After
each modeset on a tunnelled link nvkms now reads the monitor's symbol error
counters and, if every lane keeps counting errors, trains the link again.

It also used to carry JD Daniels'
[NVIDIA PR #1368](https://github.com/NVIDIA/open-gpu-kernel-modules/pull/1368)
as `0008-free-the-semaphore-surface-callback-when-the-waiter-is-already-signalled.patch`;
620.85.02 frees `cb` on `NVOS_STATUS_ERROR_ALREADY_SIGNALLED` upstream, so it is gone.

And `0010-allow-suspend-on-gb20b.patch` ([NVIDIA/open-gpu-kernel-modules#1577](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1577)):
620.73.04 added GB20B (the RTX Spark N1X GPU) to `gpuIsPowerManagementUnsupported()`,
so `RmInitPowerManagement()` sets `nv->is_pm_unsupported` and both the kernel PM
suspend notifier and `nvidia_suspend()` abort every s2idle suspend with
`NV_ERR_NOT_SUPPORTED` (`0x56`). Excluding GB20B restores s2idle suspend and
resume on N1x laptops. Keep it until NVIDIA excludes GB20B upstream.

And `0011-publish-display-events-without-waiting-for-drm-locks.patch` ([NVIDIA/open-gpu-kernel-modules#1572](https://github.com/NVIDIA/open-gpu-kernel-modules/pull/1572), fixing [#1361](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1361)):
in 620.73.04+ (still present in 620.85.02) a blocking atomic commit (DPMS off/on, suspend resume, hotplug) holds `mode_config.connection_mutex` while waiting up to 3 seconds for `NVKMS_EVENT_TYPE_FLIP_OCCURRED` from the `nvidia-modeset/` event thread, while `nv_drm_handle_content_protection_event_work` takes `mode_config.mutex` and waits on `connection_mutex`, and the event thread itself takes `mode_config.mutex` in its display/CP handlers — deadlocking the event thread until the 3-second flip timeout expires and fires the `nv_flip == NULL` warning. Moving connector content-protection state onto a dedicated `cp_lock` (`connection_mutex -> cp_lock`) keeps the event thread free of DRM locks. Carried on both architectures (`source`); keep it until NVIDIA merges the fix upstream.

And `0012-fix-dsc-correct-rc-parameter-tables-vesa-dsc-1.1.patch`:
corrects `minqp444_8b`, `maxqp444_8b`, and `ofs_und8` RC parameter table entries at 8 bpc / 8.0 bpp in `src/common/modeset/timing/nvt_dsc_pps.c` to match VESA DSC 1.1 Table E-5, fixing block/tile artifacts on strict VESA-compliant DSC sinks. Carried on both architectures (`source`).

And `0013-fix-dp-add-bigscreen-beyond-vr-headset-war.patch`:
adds the Bigscreen Beyond VR headset (`0x2709:0x1234`) to `src/common/displayport/src/dp_wardatabase.cpp`, forcing 4-lane HBR2 to avoid intermittent link-training failures at 3840x1920@90Hz DSC. Carried on both architectures (`source`).

And `0014-fix-rmapi-insert-dma-mapping-before-devmemorytable.patch` ([NVIDIA/open-gpu-kernel-modules#1542](https://github.com/NVIDIA/open-gpu-kernel-modules/pull/1542), fixing [#1540](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1540), via CachyOS `3fb943321130`):
inserts the DMA mapping into `pDmaMappingList` before `DevMemoryTable` in `intermapRegisterDmaMapping()`, preventing a failed `btreeInsert()` from unlinking a live `VirtualMemory` entry (`btreeUnlink` NULL dereference or tree-cycle deadlock on the RM API lock). Carried on both architectures (`source`).

And `0015-nvidia-drm-check-sync-file-create-for-null.patch` ([NVIDIA/open-gpu-kernel-modules#1711](https://github.com/NVIDIA/open-gpu-kernel-modules/pull/1711), fixing [#1601](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1601)):
checks `sync == NULL` instead of `IS_ERR(sync)` after `sync_file_create()` in `nv_drm_create_sync_file()`, releasing the reserved file descriptor and returning `-ENOMEM` instead of dereferencing NULL on file allocation failure. Carried on both architectures (`source`).

And `0016-nvidia-drm-allow-vmalloc-fallback-atomic-state.patch` ([NVIDIA/open-gpu-kernel-modules#1525](https://github.com/NVIDIA/open-gpu-kernel-modules/pull/1525), `ac3d0691c20d`):
allocates and frees `struct nv_drm_atomic_state` with `kvzalloc()`/`kvfree()` so high-order modeset allocations fall back to vmalloc under fragmentation instead of triggering false OOM kills. Carried on both architectures (`source`).

And `0017-nvidia-free-gsp-tsg-when-channel-group-construction-fails.patch` ([NVIDIA/open-gpu-kernel-modules#1398](https://github.com/NVIDIA/open-gpu-kernel-modules/pull/1398), fixing [#1379](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1379) and [#1408](https://github.com/NVIDIA/open-gpu-kernel-modules/issues/1408)):
frees the allocated GSP/host TSG in the `kchangrpapiConstruct_IMPL()` failure path when a later step such as `ctxBufPoolReserve()` fails on VRAM exhaustion, preventing `NV_ERR_STATE_IN_USE` and `NV_ERR_INSERT_DUPLICATE_NAME` lockouts. Carried on both architectures (`source`).

And `0018-nvidia-drm-check-state-before-put-in-revoke-modeset-permission.patch` ([NVIDIA/open-gpu-kernel-modules#1280](https://github.com/NVIDIA/open-gpu-kernel-modules/pull/1280)):
guards `nv_drm_atomic_state_base_put(state)` with `if (state)` at the `done:` label of `nv_drm_revoke_modeset_permission()` so an allocation failure in `nv_drm_atomic_state_base_alloc()` under memory pressure releases modeset locks without dereferencing NULL in `kref_put()`. Carried on both architectures (`source`).

And `0020-nvkms-read-the-dp-dual-mode-adaptor-directly-when-reported-as-dvi.patch` ([NVIDIA/open-gpu-kernel-modules#1760](https://github.com/NVIDIA/open-gpu-kernel-modules/pull/1760)):
some passive DP->HDMI adaptors do not reliably answer the GPU firmware's combined I2C read, so they are reported as DVI and the monitor is capped at 165 MHz (60 Hz at 1920x1080 on a 100 Hz monitor). When that happens with an HDMI display, nvkms reads the adaptor's registers itself and uses the maximum TMDS clock a type 2 DP->HDMI adaptor declares. `nvidia-modeset.dp_dongle_direct_read=0` turns it off. Carried on both architectures (`source`); keep it until NVIDIA reads these adaptors itself.

Patches `0003`–`0010` are carried for ARM only (`source_aarch64`).

Requires `[omarchy]` before `[extra]` and the matching `nvidia-utils` version. Omarchy carries the driver on both architectures; `nvidia-utils`'s README says why and what a driver update changes. The `linux-omarchy` recipes (x86_64 and aarch64) and `linux-omarchy-eevdf` build the same driver into their prebuilt modules, copying the shared patches (and, for `linux-omarchy-aarch64`, the ARM patches) with an `nvidia-` prefix: update them in the same change (`tests/nvidia-open-lockstep.sh` checks them).
