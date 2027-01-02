#!/usr/bin/env python3
"""Check the recipe inputs and patch ordering without preparing a kernel."""
import hashlib
from pathlib import Path
import subprocess
import sys

package = Path(sys.argv[1]).resolve()
script = r'''
source "$1"
printf '%s\0' "${source[@]}" ARRAY_END "${sha256sums[@]}" ARRAY_END "${b2sums[@]}" ARRAY_END "${source_aarch64[@]}" ARRAY_END "${sha256sums_aarch64[@]}" ARRAY_END "${b2sums_aarch64[@]}"
'''
parts = subprocess.check_output(
    ['bash', '-c', script, 'bash', str(package / 'PKGBUILD')]
).decode().rstrip('\0').split('\0ARRAY_END\0')
arrays = [part.split('\0') for part in parts]
assert len(arrays) == 6
checked = 0
for sources, sha, b2 in (arrays[:3], arrays[3:]):
    assert len(sources) == len(sha) == len(b2), 'source/checksum count mismatch'
    for name, sha_expected, b2_expected in zip(sources, sha, b2):
        if '://' in name:
            continue
        data = (package / name).read_bytes()
        for algorithm, expected in [('sha256', sha_expected), ('blake2b', b2_expected)]:
            if expected == 'SKIP':
                assert name.endswith(('.sig', '.sign', '.asc')), name
            else:
                assert hashlib.new(algorithm, data).hexdigest() == expected, name
        checked += 1

ordered = [
    '1023-ACPI-processor_idle-let-suspend-to-idle-reach-the-NVIDIA-N1x-DRIPS-state.patch',
    '1119-nvme-pci-shut-the-drive-down-for-suspend-to-idle-on-the-Surface-Laptop-Ultra-and-ProArt-P16.patch',
    '2873-pmdomain-Add-support-for-system-suspend-only-states.patch',
    '3160-pciehp-defer-system-resume.patch',
    '3161-pciehp-p16-bounded-resume-identity-retry.patch',
    '3162-n1x-coordinated-suspend-only.patch',
    '3163-soc-mediatek-p16-lps0-late-timing.patch',
    '3164-n1x-p16-automatic-admission.patch',
    '3165-acpi-n1x-preserve-drips-fallback-latency.patch',
    '3166-acpi-n1x-p16-bios305-lpi-profiles.patch',
    '3167-acpi-n1x-saturate-drips-fallback-latency.patch',
    '3168-acpi-n1x-keep-direct-idle-and-defer-stale-suspend.patch',
    '3169-acpi-n1x-preserve-broadcast-and-retry-idle-setup.patch',
]
sources = arrays[0]
assert [name for name in sources if name in ordered] == ordered
config = set((package / 'config.aarch64').read_text().splitlines())
for option in ('ACPI_PROCESSOR', 'ACPI_PROCESSOR_IDLE', 'PM_GENERIC_DOMAINS',
               'CPU_IDLE', 'ARM_PSCI_FW', 'CRYPTO_LIB_SHA256'):
    assert f'CONFIG_{option}=y' in config, option
print(f'PASS {checked} local source checksums and P16 suspend patch order/config')
