# qualcomm-glymur-power

Shared active/idle power management and `s2idle` deep-sleep plumbing for verified Qualcomm Snapdragon X2 (Glymur) laptops, depended on by board support packages:

- **Active/idle USB + PHY runtime PM and PCIe Wi-Fi wakeup (`90-qualcomm-glymur-power.rules`):** Enables runtime PM auto-suspend on idle Qualcomm USB controllers (`dwc3-qcom`), child `xhci-hcd` hosts, and QMP USB/combo PHYs (`qcom-qmp-combo-phy`, `qcom-qmp-usb-phy`) so unused USB/PHY GDSCs power down at idle (skipped on live/Try ISO sessions), and keeps wakeup disabled on Qualcomm PCIe Wi-Fi endpoints (`0x17cb`/`0x028000`) and their parent root ports so `pci_pwrctrl` power-cycles `WL_EN` across CX collapse.
- **Deep sleep (`60-qualcomm-glymur.conf`, `qualcomm-glymur-sleep`):** Selects `MemorySleepMode=s2idle` and runs a `qcom,glymur`-guarded `systemd-sleep` hook that disables wakeup on bound `dwc3-qcom` controllers and child `xhci-hcd.*` hosts across sleep (restoring previously enabled paths on resume) and soft-blocks only previously unblocked Bluetooth adapters while polling `hci_uart_qca`-backed `qcom_geni_serial` UARTs to `suspended` so `bi_tcxo` drops cleanly for APSS/CXSD/AOSD/DDR collapse.
