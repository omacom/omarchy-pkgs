#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Validate complete committed GL extensions before packaging or installation."""
import argparse
import configparser
import json
from pathlib import Path
import re
import struct
import subprocess
import tempfile

BRANCHES = ('26.08',)
ID = 'org.freedesktop.Platform.GL.aurora'
# omacom/mesa builds libvulkan_aurora.so and aurora_icd.aarch64.json (matching
# mesa-aurora and mesa-aurora-fex-guest); post-install adds a non-ICD shadow
# mask at asahi_icd.aarch64.json so priority 10 eclipses GL.default's Asahi ICD.
VULKAN_LIBRARY = 'libvulkan_aurora.so'
VULKAN_ICD = 'aurora_icd.aarch64.json'
DEFAULTS_NAME = '00-borealis-defaults.conf'


def validate_payload(root, commit):
    root = Path(root).resolve()
    if (root / '.aurora-mesa-commit').read_text().strip() != commit:
        raise ValueError('GL payload has the wrong Mesa commit')
    vulkan = f'lib/{VULKAN_LIBRARY}'
    for name in (vulkan, 'lib/libvulkan_lvp.so',
                 'lib/libEGL_mesa.so.0', 'lib/libGLX_mesa.so.0',
                 'lib/libLLVM.so.22.1', 'lib/dri/aurora_dri.so', 'lib/dri/asahi_dri.so',
                 'lib/dri/zink_dri.so', 'lib/dri/swrast_dri.so'):
        path = (root / name).resolve(strict=True)
        if not path.is_relative_to(root):
            raise ValueError(f'{name}: symlink escapes the payload')
        with path.open('rb') as stream:
            header = stream.read(20)
        if len(header) != 20 or header[:6] != b'\x7fELF\x02\x01' or struct.unpack('<H', header[18:20])[0] != 183:
            raise ValueError(f'{name}: not an AArch64 ELF library')
    # Only Mesa's own libraries may precede /app/lib. Check the aliases
    # after OSTree export too, so a stale prebuilt repo cannot pass.
    lib = root / 'lib'
    priority = lib / 'mesa'
    gallium = {p.name for p in lib.glob('libgallium*.so*')}
    expected = {'libEGL_mesa.so.0', 'libGLX_mesa.so.0', 'libgbm.so.1'} | gallium
    if not gallium or not priority.is_dir() or priority.is_symlink() or {
        p.name for p in priority.iterdir()
    } != expected:
        raise ValueError('missing or unexpected Mesa priority libraries')
    for name in expected:
        alias = priority / name
        if (not alias.is_symlink() or alias.readlink() != Path('..') / name
                or not alias.is_file() or not alias.resolve().is_relative_to(root)):
            raise ValueError(f'invalid Mesa priority link: {name}')
    for name, expected_library in (
            (f'vulkan/icd.d/{VULKAN_ICD}', VULKAN_LIBRARY),
            ('vulkan/icd.d/lvp_icd.aarch64.json', 'libvulkan_lvp.so'),
            ('glvnd/egl_vendor.d/50_mesa.json', 'libEGL_mesa.so.0')):
        data = json.loads((root / name).read_text())['ICD']
        library = data['library_path'].removeprefix('/usr/lib/aarch64-linux-gnu/GL/aurora/')
        # The loader can also use the basename with the extension's library path.
        path = root / (library if '/' in library else 'lib/' + library)
        if not path.is_file() or not path.resolve().is_relative_to(root):
            raise ValueError(f'{name}: library_path is absent from the payload')
        if path.resolve() != (root / 'lib' / expected_library).resolve(strict=True):
            raise ValueError(f'{name}: library_path selects the wrong driver')
    mask_path = root / 'vulkan/icd.d/asahi_icd.aarch64.json'
    if mask_path.is_symlink() or not mask_path.is_file():
        raise ValueError('vulkan/icd.d/asahi_icd.aarch64.json: missing shadow mask for GL.default')
    try:
        mask_data = json.loads(mask_path.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError('vulkan/icd.d/asahi_icd.aarch64.json: invalid shadow mask JSON') from exc
    if not isinstance(mask_data, dict) or 'ICD' in mask_data or 'file_format_version' in mask_data:
        raise ValueError('vulkan/icd.d/asahi_icd.aarch64.json: must shadow GL.default without defining an ICD')
    defaults_path = root / 'share/drirc.d' / DEFAULTS_NAME
    if not defaults_path.is_file() or 'hk_report_honeykrisp_driver_id' not in defaults_path.read_text():
        raise ValueError('GL payload lacks the DXVK/vkd3d driver-ID defaults')
    for lic in ('share/licenses/llvm/LICENSE.TXT', 'share/licenses/mesa/license.rst'):
        lic_path = root / lic
        if lic_path.is_symlink() or not lic_path.is_file() or lic_path.stat().st_size == 0:
            raise ValueError(f'{lic}: missing or empty license file')
    blob = (root / vulkan).read_bytes()
    expected = f'(git-{commit[:10]}), Borealis'.encode()
    if expected not in blob:
        raise ValueError('GL driverInfo lacks the pinned commit and Borealis name')
    return VULKAN_ICD


def validate(repo, commit, checkout=None):
    repo = Path(repo).resolve()
    if not re.fullmatch('[0-9a-f]{40}', commit):
        raise ValueError('expected a full Mesa commit')
    if checkout is None:
        def checkout(ref, tree):
            subprocess.run(['ostree', f'--repo={repo}', 'checkout', '--user-mode',
                            ref, str(tree)], check=True)
    manifests = set()
    for branch in BRANCHES:
        if (repo / f'aurora-mesa-commit.{branch}').read_text().strip() != commit:
            raise ValueError(f'{branch}: stale repository Mesa stamp')
        ref = f'runtime/{ID}/aarch64/{branch}'
        with tempfile.TemporaryDirectory(prefix='aurora-gl-check-') as tmp:
            tree = Path(tmp) / 'tree'
            checkout(ref, tree)
            metadata = configparser.ConfigParser(interpolation=None)
            metadata.read_string((tree / 'metadata').read_text())
            if (metadata.get('Runtime', 'name') != ID
                    or metadata.get('ExtensionOf', 'ref') != f'runtime/org.freedesktop.Platform/aarch64/{branch}'
                    or metadata.getint('ExtensionOf', 'priority') != 10):
                raise ValueError(f'{branch}: wrong GL extension identity or priority')
            manifests.add(validate_payload(tree / 'files', commit))
        print(f'{ref}: complete AArch64 GL payload, Mesa {commit}')
    if len(manifests) != 1:
        raise ValueError(f'GL branches disagree on the Vulkan ICD name: {sorted(manifests)}')
    return manifests.pop()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo', required=True)
    parser.add_argument('--commit', required=True)
    args = parser.parse_args()
    validate(args.repo, args.commit)
