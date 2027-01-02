# qcom-firmware-extract

Copies the vendor-signed Qualcomm firmware a Snapdragon laptop needs, including
the GPU zap shader and audio/compute DSP images, from the owner's own Windows
installation on the same machine, or a Googlebook's own firmware partition,
into `/usr/lib/firmware/updates/`.

The package itself contains no firmware. The files it copies never leave the
machine and are never downloaded. It is a temporary measure until laptop
vendors contribute complete firmware sets to linux-firmware.

## How it works

The device tree names every firmware file the kernel will ask for
(`firmware-name` properties). The tool keeps the names that are missing under
`/usr/lib/firmware{,/updates}`, finds each one by file name in
`Windows/System32/DriverStore/FileRepository` on an NTFS partition it can
mount read-only: with `--stage`, any such partition, and with `--install`,
only those on internal disks. A DSP device-tree image the device tree calls
`*_dtb.mbn` is also found under its Windows name, `*_dtbs.elf`, when the exact
name is missing. If Windows carries several variants and linux-firmware has a
companion image from the same device-tree node, the sibling image's hash
selects the compatible variant. When no file of the node is installed yet,
as on a first install after Windows updated a driver and kept the older
package, every file of the node comes from the one driver package whose INF
`DriverVer` Windows ranks first (date, then version). Identical duplicates are
accepted; other differing variants are skipped. The result is
installed under `/usr/lib/firmware/updates/<name>`. The GPU zap shader is
added to the initramfs through `/etc/mkinitcpio.conf.d/qcom-firmware.conf`.
If that file has gone when the image is built, for example a copy moved away
by hand, the image takes the file the kernel would load instead, or leaves the
shader out, so the build still succeeds. On the Lenovo IdeaCentre Mini
01Q8X10 both models' shaders are added, since its Snapdragon X Plus model ran
the Snapdragon X model's tree until `linux-omarchy-dtbs` 7.3-231. The DSP images are loaded from the root filesystem. What was installed, from
where, and its checksum is recorded in
`/var/lib/omarchy/qcom-firmware/manifest`.

Windows extraction remains model-independent. The firmware-partition path below is restricted to `google,mica`. A laptop whose firmware linux-firmware already ships gets nothing copied; a machine without a device tree exits at once.

## Mica Googlebook firmware

The Dell XPS Googlebook DX13267 (device-tree compatible `google,mica`) has board-signed DSP images in `image/` on its internal FAT partition labelled `modem_a`. The tool mounts that partition read-only (`ro,nosuid,nodev,noexec`) as its only automatic firmware source. Mica never falls back to Windows partitions; Windows scanning on other boards is unchanged. This path is enabled only on Mica, in both staging and installed-system modes. Removable, hotplug and USB-backed devices, including a partition whose parent reports USB transport, are excluded. Multiple eligible internal `modem_a` partitions are ambiguous and are not mounted. Slot B's `modem_b` is never read. Other Googlebook boards require separate qualification.

Split images consist of an `.mdt` header and sibling `.b00`, `.b01`, ... segments. The device tree names the header; the tool checks its bounded little-endian ELF32 program headers and requires every referenced load/hash segment at its exact size before publishing it, then stages, installs and records its segments beside it under lower-case extensions. This is a completeness check, not vendor-signature verification. Duplicate headers are accepted only when their segment sets also match. Missing or damaged manifest-recorded segments make a staged or installed split image incomplete; rerunning with an intact source repairs the set. The header is copied last. An explicit `-d DIR` remains an administrator-selected override and must contain firmware for this same board. Unnamed service tables such as `*.jsn` are not copied.

Retirement requires matching packaged replacements for the header and **every recorded segment**, compared after supported decompression. A missing, different, corrupt, hand-edited or unrecorded overriding segment keeps the whole node's extracted set. Unrecorded files are never removed. Header equality alone is not sufficient to replace a board-signed DSP image.

This package copies firmware only: it does not flash BIOS/EC firmware, alter partition layouts, install UCM profiles or speaker tuning, or enable speakers. It cannot recover an erased `modem_a` partition.

### Boot rebuild boundary

On Mica, a requested rebuild calls `omarchy-googlebook-boot rebuild` directly; it never falls back to incidental Limine or generic UEFI tooling. If the board tool is missing or fails, extraction/rebuild exits nonzero. `--no-rebuild` suppresses the call for an installer or administrator arranging a separate rebuild; it does not make the new firmware available in an existing boot image by itself.

The board tool can write the fixed A-slot boot partitions. This extractor PR does not qualify those writes or a rescue path, and package publication is not a recommendation to deploy a new boot stack. On other platforms the tool prefers `omarchy-boot-rebuild`, with the existing Limine/mkinitcpio fallback when that dispatcher is absent.

## Firmware that does not come from Windows

Some boards name firmware that must not be copied from Windows. The board
package may handle it itself, for example by processing a vendor driver file
or by holding back an image not yet tested on that board. Or the machine's
own boot firmware loads it before Linux starts, and Windows drivers do not
carry it as a file. The board package lists such names, one per line, in
`/usr/share/qcom-firmware-extract/provided.d/<compatible>.list`, where
`<compatible>` is one of the board's device-tree compatible strings. Blank
lines are ignored, and a `#` at the start of a line or after a space starts
a comment. An entry with a space inside, or a list that cannot be read, is
skipped with a warning. On that board, listed names are never searched for,
installed or reported missing, even when Windows or the stage holds a copy;
everything else is handled as usual.

A copy that an earlier `--install` put in `/usr/lib/firmware/updates` before
the name was listed stays there, and while it does, it loads before any other
copy. The tool never deletes it: matching bytes would not prove that the file
is still the one it installed, since a board's own tool may keep the same file
at that path. The next `--install` stops recording it in the manifest and
prints its path, so the board package, or the user, can remove it.

Because `--list-missing` leaves listed names out, a board must not list
firmware that a hardware check relies on unless its package installs that
firmware before the check runs. Omarchy's `install/hardware/qualcomm/firmware.sh`
looks for `adsp` in that output to decide whether to keep the DSP driver off,
so a listed ADSP image would bypass the check.

## When it runs

- **Installer, live session:** `qcom-firmware-extract --stage DIR` right
  after the disk is chosen, before anything is written. A full-disk install
  destroys the Windows partition the files come from, so this is the only
  moment they can be read. The stage is copied into the target. Running
  `--stage` again, for example with `-d`, adds the files earlier runs did
  not find.
- **Installer, hardware setup:** `qcom-firmware-extract --install --no-rebuild`
  from `install/hardware/qualcomm/firmware.sh`. Each file comes from the stage
  if it holds one, otherwise from a Windows partition still on an internal
  disk. A staged file that a later device tree names under another path is
  found by file name, after Windows, unless Windows held variants it refused
  as ambiguous. The installer builds the boot image once afterwards.
- **Installed system:** `sudo qcom-firmware-extract` uses the stage and scans
  the internal disks again for what it lacks; when nothing is missing, it does
  not touch the disks. `sudo qcom-firmware-extract -d /path/to/FileRepository`
  instead takes any driver store you can mount, including one on a USB disk
  (a Windows install of the *same model*: the files are tied to the vendor's
  signing keys). It rebuilds the boot image; reboot afterwards.

BitLocker volumes cannot be read; turn BitLocker off in Windows first.

## Retirement

When linux-firmware ships a machine's vendor directory, the tool copies nothing
and still configures its GPU firmware for early display.

Copies from Windows load before packaged firmware, so once linux-firmware ships
a file that was copied, the copy would keep loading. `qcom-firmware-extract
--retire` removes such copies. A DSP image and its device-tree image have to
come from the same release, so a device-tree node's copies go together and
only once packages ship every file the node names (a name a board lists in
`provided.d` with no file, such as one the boot firmware loads, does not hold a
node back). They go only if every copy in the node is one the manifest records,
unchanged since, a plain file in `/usr/lib/firmware/updates` itself, and not
listed in `provided.d`, and every copy has the same content as the packaged
file it would give way to (compared after decompression when the packaged file
is compressed); otherwise the node keeps all of its copies, with a warning.
Packaged firmware can be a different vendor release signed for another board,
as on the ASUS Vivobook S 15, so a copy that differs keeps loading. Nodes that
share a name are tied: when one keeps its copies, every node linked to it
through shared names keeps them too. Without the
kernel's configuration only an uncompressed packaged file counts. The manifest
stops recording a copy before it is removed, and the GPU zap shader's initramfs
entry follows to the packaged file.

Two pacman hooks run it. `80-qcom-firmware-retire.hook` runs on any change to
packaged Qualcomm firmware, before mkinitcpio's own hook rebuilds the boot image
for that change. `81-qcom-firmware-retire-on-upgrade.hook` runs when this package
is installed or upgraded, for firmware packaged before `--retire` existed, and
rebuilds the boot image itself if it retired anything.

When every supported machine is covered, drop the package; by then `--retire`
has removed every copy the manifest recorded.

Derived from Canonical's `qcom-firmware-extract` (GPL-2+).
