# ARM static QEMU

This aarch64-only split recipe provides qemu-user-static and qemu-user-static-binfmt, built from the upstream QEMU release with Arch's static configure options. It preserves Marcelo’s recipe, imported through omarchy-mac/omarchy-pkgs-aarch64#61, including licensing and binfmt behavior. It does not change x86 packages or the build workers.

## Patches

- `1000` keeps 64-bit guest mappings inside the guest's address space. Without it the arm64 kernel places x86-64 mappings near 2^48, which x86-64 code takes for kernel addresses. QEMU now chooses the address, as it does with a reserved address space: it searches the guest page table for a hole below 2^47, claims it with `MAP_FIXED_NOREPLACE`, skips past QEMU's own host mappings, and reuses freed space. `mremap` resizes in place when it can. Mappings start at 3/4 of the guest's 47 bits, as the default x86-64 layout places them. All of this only on a host that can map past 2^47, which QEMU probes at startup: an arm64 host with 39 or 42 address bits keeps the stock search and layout, as it can't hand out such an address anyway.
- `1001` passes Linux AIO (`io_setup`, `io_submit`, `io_getevents`, `io_cancel`, `io_destroy`) through to the host when guest and host share the structure layout; stock qemu-user returns ENOSYS. QEMU submits its own copies of each iocb and iovec array, checked against guest memory, so another guest thread can't change what the host kernel reads after the check. A read into a page QEMU protected for translated code is redone from the file the read was submitted with, which each read holds a duplicate descriptor for, and result errnos are translated.
- `1002` is upstream QEMU `586284af4c2c`, carried unchanged: `sigcontext.trapno` carries the real trap number instead of -1. QEMU 11.2 has it; drop the patch then.
- `1005` makes `madvise(MADV_DONTNEED)` drop only the pages that the guest names, on hosts whose pages are larger than the guest's. The host rounds the length up, so on 16K pages a program that dropped 4K could lose the 12K after it (jemalloc: `redis` for amd64 returned wrong values), and it refuses an unaligned start (V8: `node` stopped). QEMU writes the partial ends itself: zeroes, or for a private file mapping what the file holds, which a short-lived child process reads. Locked memory is refused with `EINVAL`, as on Linux. It isn't upstream QEMU.
- `1006` makes `MAP_FIXED_NOREPLACE` fail when a guest page in the range is in use, also if it shares its host page with free ones. Without it `brk` could grow into other memory on 16K pages, which crashed `node:22`. It isn't upstream QEMU.

## Updates

Updates are reviewed pins, not automatic. To move to a new QEMU release, update `pkgver` and the tarball's `sha256sums` entry together, check its detached signature against Michael Roth's key `CEACC9E15534EBABB82D3FA03353C9CEF108B584` outside the build, and rebase the patches. The epoch of 1 stays from the earlier Debian repackaging, so upstream versions sort above it. The build fails if a binfmt rule names an emulator the package doesn't ship.

## binfmt rules

The rules are generated with `--ignore-family yes`, so 32-bit ARM binaries are registered even though the script groups them with aarch64; Apple Silicon has no AArch32 execution. Native aarch64 stays excluded. Rules use the persistent and preserve-argv0 flags and never the credential flag.
