# Moving linux-omarchy for aarch64 to 7.4

Notes from moving this package from 7.3.8 to 7.4 on 2026-12-23. The kernel is ahead of `linux-omarchy`, which stays on 7.3 for x86_64.

## Shared patches

Dropped, because 7.4 has them: `0220`, `0292`, `0293`, `0302`, `0320`, `0450`, `0452`, `0455`, `0549`, `0565`, `0680`, `0702`, `0707`, `0776`, `0777` and `0863`. `0711` and `0712` go because 7.4 has PerfOpt support of its own. `0460` and `0461` are the copies from `linux-omarchy` 7.3.10, which fit 7.4 as they are.

BORE is 7.0.6 for 7.4 (`0110`). `0140`, `0152`, `0153`, `0154`, `0296`, `0400`, `0518`, `0551`, `0605`, `0685`, `0771`, `0860` and `8206` had to change for 7.4, so they and `0110` have no signature here. They get one again when `linux-omarchy` has its own 7.4 versions. `0110` is `linux-omarchy`'s patch for 7.3.11 apart from one line of context.

## Dropped from this package's own patches

| Patches | Why |
|---|---|
| `1031`, `1084`, `1118` | In 7.4 |
| `1083` | 7.4 retries an early UCSI failure itself, but for one second. The new `1083` makes that ten seconds again |
| `2301`, `2302`, `2305` | LPASS macro fixes, in 7.4 |
| `2315`-`2317`, `2338`, `2372`, `2382`, `2383` | Surface Laptop 8, in 7.4 |
| `2445`-`2447` | PS883x retimer fixes, in 7.4 |
| `2502` | 7.4 has all three parts: the check in `efivar_lock()`, `pmic_glink`'s probe deferral and the `dma-coherent` USB controllers |
| `2540`-`2542`, `2550`-`2553`, `2560`-`2562`, `2640`-`2642` | Laptops whose trees are in 7.4 |
| `2620`, `2621` | Glymur's and Mahua's PCIe3 PHY, in 7.4 |
| `2860`, `3055`, `3056` | Kalambo's display compression entry and Mahua's GPU, in 7.4 |
| `2923`-`2936`, `2955` | CSI-2 PHY, CAMSS on Glymur and the V4L2 callbacks, in 7.4 |
| `2984`, `2998`, `2999`, `3010`, `3096`-`3102` | In 7.4 |
| `0082`, `0128`, `0163`, `0164` in `linux-omarchy-dtbs` | In 7.4 |

## Patches whose code changed

- `1020` (mail 4), NVIDIA: SAUCE: watchdog: sbsa_gwdt: stop the watchdog across the whole system-sleep transition: 7.4 programs the timeout again in the resume callback this replaces, so sbsa_gwdt_sleep_restart() does that before it starts the watchdog.
- `1020` (mail 7), NVIDIA: SAUCE: pmdomain: Treat unconstrained CPU wake latency as unlimited: 7.4 takes the smallest device latency below the CPU wakeup limit, so no_constraint is cleared when a device sets one.
- `1073`, thunderbolt: check for a PCI NHI before treating it as one: 7.4 has the Apple links in the PCI glue, what is left is the check in icm_probe(), which 7.4 still calls for a USB4 host that is not on PCI.
- `2008`, thermal/drivers/qcom/tsens: Drop __init from the per-SoC ->init callbacks: 7.4 adds init_8952(), which loses __init like the others.
- `2121`, dt-bindings: media: qcom,x1e80100-camss: correct resources: 7.4 describes the five and eight entry iommus lists itself, what is left is the example.
- `2152`, arm64: qcom: add Surface Pro 11 platform support: 7.4 has the volume keys, with up on GPIO 6 and down on GPIO 8, and the Surface Pro 11 entry of the aggregator registry, so those hunks are gone.
- `2162`, media: i2c: add Surface Pro 11 camera sensors: 7.4 passes the client info to set_fmt and get_selection.
- `2171`, drm/msm: Centralize the standalone drm device check for GPU: 7.4 already checks for a GPU node next to msm_separate_gpu_kms_components(), so both checks move into msm_gpu_use_separate_drm_dev().
- `2208`, i2c: qcom-cci: Reset the controller when it resumes: 7.4 calls cci_init() from cci_reset(); the init after the reset stays, it is harmless twice.
- `2283`, PCI: qcom: Implement shutdown() callback: 7.4 replaces the force argument of dw_pcie_suspend_noirq() with pp.suspend_poweroff.
- `2284`, PCI: qcom: Power the controller down when hibernating: 7.4 replaces the force argument of dw_pcie_suspend_noirq() with pp.suspend_poweroff.
- `2309`, phy: qualcomm: qmp-combo: Add hardware-specific DP PHY config fields: 7.4 adds a V456 PHY table, which gets its own AUX_CFG2 and PHY_CFG1 registers.
- `2329`, phy: qualcomm: phy-qcom-eusb2-repeater: Fix SMB Power leakage issue: 7.4 puts the base address into the regmap.
- `2335`, usb: dwc3: qcom: Add support to skip phy management by USB core: 7.4 adds a property of its own to this array, so it needs 8 entries.
- `2408`, thunderbolt: nhi: Let host glue mask and dispatch ring interrupts: 7.4 computes interrupt_index before it masks the ring.
- `2420`, drm/msm: Compress external DisplayPort streams with DSC: 7.4 renamed msm_dp_write_p0() to msm_dp_write_pn().
- `2500`, arm64: dts: qcom: zenbook-a16: describe the EC, Wi-Fi, Bluetooth and board supplies: 7.4 has the EC driver and its Kconfig entry, so this now only takes the keyboard backlight out of them. The binding is still ours.
- `2762`, platform/surface: aggregator_registry: Add the Surface Laptop 8 15-inch: 7.4 lists the 13.8 inch model as surface-laptop-8-13in, our tree and the QSEECOM list use surface-laptop-8-13p8, so it gets an entry too.
- `2787`, firmware: qcom: scm: Allow QSEECOM on the Glymur and Mahua families: 7.4 has the Glymur QCB and Kalambo CRD entries, which qcom,glymur and qcom,kalambo cover.
- `2821`, arm64: dts: qcom: Split IdeaCentre Mini into a common DTSI: the board's QREF supplies from 7.4 move into the common file with the rest.
- `2892`, thunderbolt: Let an NHI have its USB3 tunnels re-activated after the noirq resume: 7.4 splits the device link setup, the check for native_ports_ordered moves to the warning.
- `3014`, media: iris: Fix use-after-free on unbind with open sessions: 7.4 allocates the core with devm_kzalloc_obj(), this uses kzalloc_obj().
- `3018`, media: iris: Skip DMA mask setup when the core device has no IOMMU: 7.4 creates the context bank devices in probe, the check goes before the DMA mask of the core.
- `3019`, media: iris: Enable Secure PAS support with IOMMU managed by Linux: 7.4 detects the firmware generation after the load, so the region stays mapped until then and qcom_mdt_pas_load() takes the place of qcom_mdt_load().
- `3020`, media: iris: Replace enum-indexed clock and power domain tables with per-block structures: 7.4 adds the AR50LT platform with the enum indexed tables, which this also converts.
- `3021`, media: iris: Add power sequence for glymur: 7.4 has the set_preset_registers and interrupt_init operations, which Glymur needs too.
- `3024`, media: iris: Add platform data for glymur: 7.4 has separate Gen1 and Gen2 firmware descriptions and moves the slice limit, the watchdog mask and the interconnect multiplier into the platform data.
- `3033`, soundwire: qcom: Add multi-master, SCP_ADDRPAGE cache, and PCM port support: 7.4 has the page register cache and the EE window registers, what is left is the multi-master support. 7.4 also enables the CPU interrupts on controllers behind a codec, this keeps 7.3's check for ctrl->mmio.
- `3035`, ASoC: SDCA: Add DT/non-ACPI class support, SimpleJack, PDM terminals, and DAI caps: 7.4 has the class library and the callbacks for the SDCA tables, what is left is the jack callback, the DAI limits and PDM.
- `3037`, ASoC: codecs: Add Qualcomm Tambora (WCD9378) SDCA codec driver: 7.4 has a first version of this driver, which treats every plug as headphones. This replaces it with ours, which detects the jack.
- `3061`, platform: arm64: asus-glymur-ec: Support ASUS Zenbook 14 UX3480QA: 7.4 does not include linux/unaligned.h here.
- `3063`, media: iris: add mahua platform data and enable qcom,mahua-iris: see 3024 for the platform data changes in 7.4.

## Fixes for bugs that are new in 7.4

7.4 brought bugs that 7.3.8 doesn't have. `3200` to `3216` fix the ones that matter on our machines. Each goes once the 7.4.y we build on has it, so check them first on the move to 7.4.1.

| Patch | 7.4 change with the bug | What breaks without it | Fix |
|---|---|---|---|
| `3200` | 1bda647ce61b | The machine resets when a DisplayPort or eDP link fails to come up | mainline 190629f1cdcd, fitted to our `2360` |
| `3201` | ae35ac13e1a5, also in 7.3.11 | The clock offset of the MateBook E Go, PMIC LEDs | posted 2026-12-13 |
| `3202` | 11a44c6087c6 | The boot, if the firmware does not know one of a chip's bandwidth votes | posted 2026-11-23, withdrawn, a guard here |
| `3203` | b5269bf0e1ad | The GPU, if the firmware lists GMxC without a level | posted 2026-11-23, a guard here |
| `3204` | 32299b29a887 | CPU frequency scaling over ACPI with a guaranteed performance of zero | mainline 10f7b47057ae |
| `3205` | cb351e3f304b | An hour's wait at boot if the firmware gives no MPAM latency | mainline f70ef34e7be1 |
| `3206` | 8a3c76523e44 | Realtek network ports that suspend with a link up | mainline 4b1a661697a3 |
| `3207` | 8a3c76523e44 | An RTL8125B at 100 Mbps after sleep | posted 2026-12-22 |
| `3208` | 677f8f8c4c5f | Sending on the RTL8127A, the 10 gigabit port of the GB10 desktops | posted 2026-11-29 |
| `3209`, `3210` | 6d531b9af16e | Receiving on the RTL8922A and, during scans, the RTL8852AE | mainline 2e57a53c00d8, posted 2026-12-21 |
| `3211` | 6d531b9af16e | A crash when a Wi-Fi 7 link goes away | posted 2026-12-08 |
| `3212` | b2ba99cf6f7b | btrfs turns read-only when a program is killed at the wrong moment | mainline b915605b2d7f |
| `3213` | 1ad5e807f716 | 4K screens on AMD cards with fragmented memory | mainline cb0a63f0c96e |
| `3214`, `3215` | 6ccf49f79327 | BPF programs with a 32-bit loop counter on the stack, or with an array lookup by the loop's counter | mainline c1e03c8479e3, 37f84dfb1659 |
| `3216` | 044e5f30b3e0 | Writes a program has queued with io_uring are lost if it exits before they start | mainline ecb0532fecca |

`2379` is mainline's version now (56b6491587cc). 7.4's `hamoa.dtsi` has an empty `port` on the Bluetooth UART, and the version we had on 7.3 took any port for an M.2 slot. Every X1 laptop with a soldered chip was left without Bluetooth.

`3141` only had to follow a new include in `ufs-qcom.h`.

Known and left for 7.4.y, because they are rare or cost speed only: fsync of large files on btrfs, the other io_uring fixes, FreeSync detection on AMD, HDA autosuspend after a codec reload, the RTL8723BS fixes. Without a fix anywhere yet: the RTL8852AE decrypts in software while NetworkManager's P2P device has the same address (`wifi.scan-rand-mac-address=no` avoids it), and AMD cards with DCN 4.0.1 can panic (693c2e04e3f1, also in 7.3.9).

## Configuration

Renamed in 7.4, so they had to be set again: `RTW88_8723BS` (was `RTL8723BS`), `VIDEO_MAX96724` (was `VIDEO_MAX96712`), `VIDEO_MAX9296A` (was `VIDEO_MAX96714`), `MCP47FEB02_I2C` and `MCP47FEB02_SPI` (was `MCP47FEB02`). `HID_PULSAR` has taken over `HID_KYSONA`'s mice. `RTW88_8723BS` loads `rtw88/rtw8723b_fw.bin` instead of `rtlwifi/rtl8723bs_nic.bin`; `linux-firmware-realtek` 20261124 has both.

Three parts that 7.3 always built now have an option of their own, off by default, and are on here:

- `PNFS_BLOCK_LAYOUT`: block layouts in the NFS client.
- `PCS_XPCS_PLATFORM`: the generic driver in `pcs_xpcs`.
- `CEPH_FS_INLINE_DATA`: small files that older CephFS clusters keep in their metadata.

`ACPI_WMI` stays off. 7.4 lets it build on arm64 and has amdgpu, radeon and xe select it, so this takes a patch, the new `1014`. The core competes with the Dell hotkey driver (`1013`) for `PNP0C14`, and nothing on arm64 uses it yet.

New, and on: `EC_LENOVO_YOGA_SLIM7X_GEN11` for the X2 Yoga Slim 7x and `BT_HCIBTUSB_QCOM` for the QCC2072 on USB.

## Device trees

- The PHY of each PCIe port on MSM8998 and SC8180X moved from the controller to the port. Our SC8180X boards still have `perst-gpios` on the controller. The driver reads it there and warns "Reusing PERST# from Root Complex node". They should move to `reset-gpios` on the port.
- 7.4's boards list the supplies of the PCIe reference clocks (`vdda-qref*` on `tcsr`). Our own boards without them get dummy regulators.
- `glymur-crd.dtsi` turns on an SD card slot. `0200` in `linux-omarchy-dtbs` keeps it off on the Anduril BlueChip.
- Our `2152` had the Surface Pro 11's volume keys the other way around from 7.4, which has up on GPIO 6 and down on GPIO 8. 7.4's is what ships now.

## Differences that stay

They came up in the comparison with 7.3.8-29. None takes something away from a laptop we support.

- Ten X2 laptops whose tree has the GPU off no longer get a render node (cf27afc3bd6e): `kalambo-hp-omnibook-5-14-he1xxx`, `kalambo-lenovo-ideapad-5x-2in1-14q8y11`, `kalambo-lenovo-ideapad-slim5x-13q8y11`, `kalambo-lenovo-ideapad-slim5x-15q8y11`, `kalambo-lenovo-thinkbook-14-gen9`, `mahua-acer-swift-sfsp14-q51t`, `mahua-hp-elitebook-6-g2q`, `mahua-hp-omnibook-5-bf1xxx`, `mahua-hp-omnibook-x16` and `mahua-lenovo-thinkpad-t14s-gen7-lcd`. On 7.3 the node is there without a GPU behind it, and Hyprland aborts unless `LIBGL_ALWAYS_SOFTWARE=1` is set. Without the node Hyprland, Quickshell and foot draw on the CPU by themselves. Tested with a stand-in display driver in a virtual machine.
- Fn+Space on the ThinkPad T14s Gen 6 only reports the new brightness and no longer sends a key (7de070313d44). The EC has already changed the light, so on 7.3 Omarchy's key binding changes it a second time.
- `/dev/net/tun` devices without an owner need `CAP_NET_ADMIN` (ffdf678dd166), `br_netfilter` does nothing in user namespaces (18e03721933c) and `xt_IDLETIMER` works in the first network namespace only (9f841ee30156).
- On AMD cards HDMI TV modes use limited range RGB (d23f735d0eac) and HDMI 2.1 links are on (5fd3b60d9b80). nouveau sets modes atomically (2652aca460dc).
- Modules upstream removed: `vub300`, `moxa`, the VME drivers, `llc2`, `test_bpf`, `hisi_sec` (`hisi_sec2` stays) and the `bfs` file system. `adis16201` has taken over `adis16203`, and the switch driver for the KS8995 its SPI driver.

## To test on a laptop

- Boot, with the disk unlock prompt on the internal keyboard.
- Sleep: `qcom_stats` has to show CX and AOSS collapse, as on 7.3.8.
- Sound on a laptop with SDCA codecs, whose kernel library is new in 7.4 (`3035`, `3037`). Plug in headphones and a headset.
- Video decoding on Glymur and X1 (`3012` to `3024`, rebased the most).
- Cameras: the Surface Pro 11's (`2162`) and the Zenbook A16's.
- USB-C displays, on the port and through a dock (`2306` to `2449`).
- The Surface Pro 11's volume keys.
