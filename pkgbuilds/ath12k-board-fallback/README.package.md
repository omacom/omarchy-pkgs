# ath12k-board-fallback

Wi-Fi for Qualcomm cards that linux-firmware does not list yet.

ath12k needs board data for the exact card: radio calibration and power limits. It looks the
card up in `board-2.bin` by the card's PCI vendor, device and subsystem IDs and the board ID the
card reports. When no entry matches, it loads `board.bin`, and when there is none, the card has
no Wi-Fi. linux-firmware's QCC2072 file lists 2 of the 8 cards Qualcomm's Windows driver knows,
and its WCN7850 file lacks 6 of 32, so a laptop with one of those cards comes up without Wi-Fi.

ath11k finds its board data the same way, and the tool covers four of its cards too, all
WCN6855s linux-firmware doesn't list. The HP OmniBook X 14's (`105b:e108`), the HP OmniBook 3
14's (`103c:8d9a`) and the Lenovo ThinkCentre neo 50q QC's (`17aa:e12a`) get the same board file
as `105b:e105` from their Windows drivers, and that card's record gave the OmniBook X 14 a
working link. ASUS's (`105b:e130`, in the Vivobook S 14, S 16, 14 and 16) runs on a file per
model in Windows, which linux-firmware doesn't have. It gets linux-firmware's generic NFA765
record (`105b:e0ce`), on which the Vivobook S 16 and the Vivobook 14 reach full speed.

## Why a card's family is enough

The cards are M.2 modules, such as Foxconn's NCM825A, that several makers fit in their laptops
under their own subsystem IDs. Qualcomm's Windows driver gives every card of one module family
the same board file, and linux-firmware does the same: every card it lists in a family has the
same record. `cards` maps each card to its family and each family to the linux-firmware records
that hold its data.

## What the tool does

`ath12k-board-fallback` runs from a pacman hook whenever linux-firmware's `ath12k` or `ath11k`
files or the card list change, and when this package is installed. For each Qualcomm Wi-Fi chip
in the machine:

- If linux-firmware lists the machine's card, it does nothing, and removes a copy it installed
  earlier.
- If a package installs its own `board.bin` for the chip, it does nothing, and removes a copy it
  installed earlier.
- Otherwise, when `cards` knows the card's family, it copies the family's record from the
  installed linux-firmware to `/usr/lib/firmware/updates/<driver>/<chip>/<hw>/board.bin`. The
  driver reads `board.bin` only when `board-2.bin` has no entry for the card, so the copy stops
  being used once linux-firmware lists the card, and the next run removes it.

It never removes a file it did not install or that changed since, and it records what it
installed in `/var/lib/ath12k-board-fallback/installed`. The driver reads the board data when
it probes the card, so a new copy takes effect after a reboot. `ath12k-board-fallback --check`
prints what it would do. The board data comes from the machine's own linux-firmware.

## Firmware a linux-firmware release broke

`firmware-fixes` lists firmware files that stopped working in a linux-firmware release, each with
the last working version, which this package ships compressed in
`/usr/lib/firmware/ath12k-board-fallback`, a folder no driver reads. On a machine with the chip,
while the installed linux-firmware has the broken version, the tool copies the working one to
`/usr/lib/firmware/updates`. It removes the copy as soon as linux-firmware has any other version,
older or newer. It never replaces a file someone else put there. When that file is the same working
version, put there by hand, compressed or not, the tool names it once it is no longer needed.

To retire a fix, remove its line from `firmware-fixes`. The next run then removes the copies the
tool made for it, unless they changed since. A machine that still has the broken linux-firmware
loses its working copy too, so keep the line, and the firmware it names, until every channel has a
linux-firmware that works.

After a change, shut the machine down and start it again. Some owners found that a restart alone
does not bring a card back that failed to start.

linux-firmware 20261224's `amss.bin` for the WCN6855 is the one it covers. hw2.1 cards don't start
on it and have no Wi-Fi, with `failed to power up mhi: -110` in the kernel log, on Snapdragon and
AMD laptops alike. They get the version from linux-firmware 20261124
([omarchy#24845](https://github.com/omacom/omarchy/issues/24845), [ath11k
list](https://lists.infradead.org/pipermail/ath11k/2026-December/010186.html)). hw2.0 cards load
the same file and have the same PCI ID, so they get it too.

## Upstream

The board data is unnecessary once linux-firmware's `board-2.bin` has an entry for each card,
pointing at the record its family already uses there. The firmware fix is unnecessary once
linux-firmware has a WCN6855 `amss.bin` that starts, and can then be retired as described above.
