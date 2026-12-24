# Omarchy Secure Boot Root CA (Public Certificate)

`root.pem` is the **public X.509 certificate** for the Omarchy Secure Boot Root
CA (DER SHA-256:
`b9b3aef73dd1b80336f2ecd768a96d7697decbc1e22e23c6f9311c069c997307`).

It contains **no private key** and is intentionally public. `bin/efi-sign-pkg`
passes it to `sbverify --cert` during `publish.yml` to verify that EFI
signatures (`linux-omarchy`, `linux-omarchy-eevdf`, `linux-omarchy-muqss`,
`linux-omarchy-efi-signed`, `systemd-boot-omarchy-signed`, and
`fwupd-efi-omarchy-signed`) chain to the Omarchy Root CA before publishing.
