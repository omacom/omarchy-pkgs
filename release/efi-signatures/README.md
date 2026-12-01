# Detached EFI Authenticode signatures

Detached DER-encoded PKCS#7 `SignedData` signatures for x86_64 `linux-omarchy`
`vmlinuz` binaries, named `<sha256-of-unsigned-vmlinuz>.sig`. Raw RSA
signatures will not attach.

Extract from a signed kernel image:

    sbattach --detach release/efi-signatures/$(sha256sum vmlinuz.unsigned | awk '{print $1}').sig vmlinuz.signed

`publish.yml` attaches and verifies each signature against
`release/efi-ca/root.pem` with `bin/efi-sign-pkg` before publishing.
