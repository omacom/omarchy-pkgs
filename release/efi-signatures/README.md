# Detached EFI Authenticode signatures

Detached DER PKCS#7 signatures for x86_64 `linux-omarchy` `vmlinuz` binaries,
named `<sha256-of-unsigned-vmlinuz>.sig`. `publish.yml` attaches and verifies
them with `bin/efi-sign-pkg` before publishing.
