# omarchy-googlebook-boot

Boots Omarchy on Snapdragon Googlebooks, such as the Dell XPS 13 9345
Googlebook ("Mica").

## Why it exists

A Googlebook has no UEFI. Its firmware (coreboot and Depthcharge) boots
Android-style images from fixed partitions on the internal disk, so Limine and
unified kernel images never run. This package builds those images from the
same pieces every Omarchy install has (`linux-omarchy`, its mkinitcpio
initramfs, `linux-omarchy-dtbs` and the Limine command line files) and writes
them to the A slot.

| Partition | Holds |
| --- | --- |
| `boot_a` | The kernel, lz4 compressed (Android boot image v4) |
| `vendor_boot_a` | The mkinitcpio initramfs and the kernel command line (vendor boot v4) |
| `init_boot_a` | An empty archive; Depthcharge requires one and appends it to the initramfs |
| `dtbo_a` | The board's device tree and an empty overlay (Android DT table v1) |

It never writes slot B, `vbmeta`, the partition table or `userdata`. It finds
the partitions on the disk the running root is on, never by label alone, since
an installer stick carries the same labels. Every write is read back, and slot
B and `vbmeta` are hashed before and after.

## When it runs

- **Kernel or initramfs change:** mkinitcpio's post hook runs
  `omarchy-googlebook-boot update --hook` after the default
  `linux-omarchy` initramfs is built.
- **Device tree or tool change:** a pacman hook runs the same command.
- **Omarchy's lifecycle:** entrypoints in `/usr/lib/omarchy/googlebook-boot`
  serve `omarchy-lifecycle-dispatch` (owner provisioning, `omarchy update`'s
  boot check, update takeover, hardware setup). Factory reset is refused for
  now.

`update --hook` does nothing on a machine that is not a Googlebook, or while
the command line has no `root=` yet (an install in progress).

## Commands

```
omarchy-googlebook-boot status         # board, kernel, command line, slot A state
omarchy-googlebook-boot verify         # does slot A hold what the system builds?
sudo omarchy-googlebook-boot update    # write what changed
sudo omarchy-googlebook-boot rebuild   # rebuild the initramfs, then update
```

If an update is interrupted and the laptop no longer boots, boot the Omarchy
installer stick, unlock and mount the system, `arch-chroot` into it and run
`omarchy-googlebook-boot rebuild`.

Image builders (the Omarchy installer stick) pack the same four images from
given files on any machine, and list the boards with their device trees:

```
omarchy-googlebook-boot pack OUTDIR KERNEL INITRAMFS DTB CMDLINE
omarchy-googlebook-boot boards         # "<compatible> <dtb under /boot/dtbs/linux-omarchy/>"
```

## Command line

Read from the files Limine's entry tool reads, in its order:
`/usr/share/limine-entry-tool.d/*.conf`, `/etc/limine-entry-tool.conf`,
`/etc/limine-entry-tool.d/*.conf`, then `/etc/default/limine`. Only
`KERNEL_CMDLINE[default]` counts. The package adds `clk_ignore_unused`,
`pd_ignore_unused`, `mem_sleep_default=s2idle` and `console=tty0` unless a
file already sets them. It must fit in 2047 bytes.

## Adding a Googlebook

Add its compatible string and device tree to `board_dtb` and `BOARDS` in the
tool, and its initramfs drivers to `90-omarchy-googlebook.conf`.

## Tests

```
./test.sh
```

Runs unprivileged against a fixture root and file-backed partitions. With
`OMARCHY_GOOGLEBOOK_BOOT_GOLDEN` pointing at the images proven on a Mica
(`Image`, `boot.img`, `vendor_boot.img`, `dtbo.img`, `mica.dtb`,
`overlay.dtbo`), it also checks that the tool rebuilds them.
