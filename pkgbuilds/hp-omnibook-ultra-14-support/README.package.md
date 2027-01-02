# hp-omnibook-ultra-14-support

System sleep and power management plumbing for the HP OmniBook Ultra 14 (Snapdragon X2 Elite / Glymur, board `8F03`, compatible `hp,omnibook-ultra-kg0xxx`):

- **Power management and deep sleep (`qualcomm-glymur-power`):** Pulls in the shared Glymur USB/PHY runtime PM rules, PCIe Wi-Fi wakeup policy, `MemorySleepMode=s2idle`, and `qualcomm-glymur-sleep` hook (dropping USB DWC3 and child `xhci-hcd.*` wakeups plus unblocked Bluetooth adapters while waiting for the Bluetooth UART to runtime-suspend so `s2idle` reaches APSS, CXSD, AOSD, and DDR collapse cleanly).
