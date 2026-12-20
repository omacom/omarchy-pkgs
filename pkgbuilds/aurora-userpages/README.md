# aurora-userpages

The `userpages` helper from `tools/aurora-userpages/` in `omacom/linux-aurora`,
which launches a process tree with 4 KiB userspace pages (`userpages 4k COMMAND`)
on 16 KiB Apple Silicon Aurora kernels booted with `user4k=on`.

It is packaged separately from `linux-aurora` so updating or shipping this
userspace helper does not trigger a full kernel rebuild or change the running
kernel release (`uname -r`). Kernel command-line setup (`user4k=on` for both
GRUB and Limine, with `user4k=off` opt-out preserved) is owned by
`omarchy-mac-boot`, so this package intentionally omits any `/etc/default/grub.d`
drop-in or `grub-mkconfig` hook.
