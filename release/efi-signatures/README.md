# Detached EFI Authenticode signatures

Detached DER-encoded PKCS#7 `SignedData` signatures for `x86_64` and `aarch64`
EFI binaries (`linux-omarchy` `vmlinuz`, `linux-omarchy-efi-signed`
`vmlinuz.efi.signed`, and `systemd-boot-omarchy-signed`
`systemd-boot{x64,aa64}.efi.signed`), named `<sha256-of-unsigned-efi>.sig`. Raw
RSA signatures will not attach.

Extract from a signed EFI image:

    sbattach --detach /tmp/raw.sig image.signed
    openssl pkcs7 -inform DER -in /tmp/raw.sig -outform DER -out release/efi-signatures/$(sha256sum image.unsigned | awk '{print $1}').sig

`publish.yml` attaches and verifies each signature against
`release/efi-ca/root.pem` with `bin/efi-sign-pkg` before publishing.
