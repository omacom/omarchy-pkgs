# samsung-galaxy-book4-edge-16-support

Hardware support for the Samsung Galaxy Book4 Edge 16 (NP960XMA, NP960XMB; Snapdragon X Elite) that no upstream package carries yet. Omarchy's hardware setup installs it on that laptop only.

| File | What it does |
| --- | --- |
| `63-…-bluetooth.rules`, `bdaddr`, `…-bdaddr@.service` | The WCN7850's NVM has no Bluetooth address (Windows supplies one), so the controller stays unconfigured. This sets a stable locally administered address made from the machine ID. The same as in `samsung-galaxy-book4-edge-14-support`, from Jonny Heggheim's board package (github.com/hegjon/omarchy-galaxy-book4-edge). |
| `X1E80100-GalaxyBook4Edge-tplg.bin` | The name the tree gives the sound topology, linked to linux-firmware's `X1E80100-CRD-tplg.bin`, as on the 14. It is in `/usr/lib/firmware/updates`, so the two packages don't share a path. The UCM profile is in Omarchy's alsa-ucm-conf. |
| `usb4.bin.xz` | The USB4 host router's firmware, which linux-firmware added on 2026-12-01, after its 20261124 release. The kernel tries the plain name first, so linux-firmware's own copy takes over once it ships. Drop it then. |

It depends on `qualcomm-camera-relay`, the shared plumbing for the front camera's relay. The front camera still needs a tuning for this laptop in Omarchy.

The keyboard's udev tags, which the 14's package carries, come from Omarchy itself on this model.
