# hp-omnibook-ultra-14-support

System sleep and power management plumbing for the HP OmniBook Ultra 14 (Snapdragon X2 Elite / Glymur, board `8F03`, compatible `hp,omnibook-ultra-kg0xxx`):

- **Deep sleep (`60-hp-omnibook-ultra-14.conf`, `hp-omnibook-ultra-14-sleep`):** Selects `MemorySleepMode=s2idle` (PSCI `SYSTEM_SUSPEND` / `"deep"` fails with `-EOPNOTSUPP` `-95` on Glymur firmware) and runs a device-tree-guarded `systemd-sleep` hook that keeps PCIe4 Wi-Fi wakeup disabled, drops USB DWC3 (`a{0,2,6,8}00000.usb`) and child `xhci-hcd.*` wakeup, and soft-blocks only unblocked Bluetooth adapters while asleep so `s2idle` drops `bi_tcxo` and reaches full APSS, CXSD, AOSD and DDR collapse with clean Wi-Fi, USB camera, and Bluetooth resume (including under Secure Boot with `iommu.passthrough=0`).
- **Active/idle power management (`90-hp-omnibook-ultra-14-power.rules`):** DMI-guarded (`HP` / `8F03`) udev rules enabling runtime PM autosuspend on Qualcomm USB controllers/PHYs (skipped on live ISO mounts) and disabling wakeup on the PCIe4 Wi-Fi root port (`0004:00:00.0`) and WCN7850 endpoint (`0004:01:00.0`) so `pci_pwrctrl` power-cycles `WL_EN` cleanly across CX collapse.
