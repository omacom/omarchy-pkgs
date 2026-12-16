# Kernel Module Signing Certificate

`omarchy-modules.pem` is the self-signed X.509 v3 certificate for Omarchy's
out-of-tree kernel module signing key (`Omarchy Kernel Module Signing 1`,
RSA-4096, SHA-512, `CA:FALSE`, `digitalSignature`, EKU Code Signing and
`1.3.6.1.4.1.2312.16.1.2`, valid 2026-12-09 to 2031-12-09).

- SHA-256: `06:63:2E:0C:E7:BD:4E:58:72:11:19:07:E1:2D:A6:64:21:4B:D0:2B:88:E1:32:06:DD:09:09:30:95:5F:39:41`
- Serial: `3f:61:f7:7b:72:87:9f:f3:95:e1:ff:90:17:fc:50:12:87:25:6e:16`

The private key lives non-exportably in Cloud HSM. The four `linux-omarchy*`
kernels embed this public certificate via `CONFIG_SYSTEM_TRUSTED_KEYS` so
kernels running under UEFI Secure Boot lockdown verify out-of-tree modules
built outside the kernel recipe.
