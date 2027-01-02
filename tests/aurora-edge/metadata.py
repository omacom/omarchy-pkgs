#!/usr/bin/env python3
"""Check the Aurora recipes and their declared compatibility upgrade versions."""
import concurrent.futures
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NAMES = ['linux-aurora', 'aurora-userpages', 'mesa-aurora', 'mesa-aurora-fex-guest', 'aurora-flatpak-gl',
         'aura', 'm1n1-aurora', 'uboot-aurora', 'aurora-bless',
         'speakerguardd', 'aurora-audio', 'alsa-ucm-conf-aurora', 'omarchy-aurora-firmware',
         'speakersafetyd', 'bankstown', 'triforce-lv2', 'lzfse', 'aurora-scripts', 'aurora-fwextract',
         'muvm', 'fex-emu', 'fex-emu-rootfs-arch', 'widevine']
# Same-name imports from asahi-alarm, with the version each replaces on installed Macs.
# Each tracks its upstream through a reviewed watch (docs/upstream-sources.md).
ASAHI_ALARM_IMPORTS = {'speakersafetyd': '2.0.1-1', 'bankstown': '1.1.0-2', 'triforce-lv2': '0.3.2-1',
                       'lzfse': '1.0-1', 'muvm': '0.7.0-1'}
REVIEWED = [*ASAHI_ALARM_IMPORTS, 'aurora-scripts', 'aurora-fwextract', 'widevine']


_FAST_LIB_DIR = None
_FAST_LIB_TMP = None


def _cpu_limit():
    n = len(os.sched_getaffinity(0)) if hasattr(os, 'sched_getaffinity') else (os.cpu_count() or 1)
    try:
        parts = Path('/sys/fs/cgroup/cpu.max').read_text().split()
        if len(parts) == 2 and parts[0] != 'max':
            quota, period = int(parts[0]), int(parts[1])
            if period > 0:
                n = min(n, max(1, (quota + period - 1) // period))
    except OSError:
        pass
    return n


def _makepkg_library():
    global _FAST_LIB_DIR, _FAST_LIB_TMP
    existing = os.environ.get('MAKEPKG_LIBRARY')
    if existing:
        return existing
    if _FAST_LIB_DIR is None:
        helper = ROOT / 'helpers/fast-makepkg.sh'
        if helper.is_file():
            _FAST_LIB_TMP = tempfile.mkdtemp(prefix='aurora-libmakepkg-')
            _FAST_LIB_DIR = subprocess.check_output(
                ['bash', str(helper), os.path.join(_FAST_LIB_TMP, 'lib')], text=True).strip()
    return _FAST_LIB_DIR


@functools.lru_cache(maxsize=None)
def srcinfo(name):
    # The checkout can be read-only in CI; makepkg still requires a writable build directory.
    with tempfile.TemporaryDirectory(prefix='aurora-srcinfo-') as build:
        env = {**os.environ, 'BUILDDIR': build, 'PKGDEST': build,
               'SRCDEST': build, 'SRCPKGDEST': build, 'LOGDEST': build}
        lib = _makepkg_library()
        if lib:
            env['MAKEPKG_LIBRARY'] = lib
        output = subprocess.check_output(
            ['makepkg', '--printsrcinfo'], cwd=ROOT / 'pkgbuilds' / name,
            env=env, text=True)
    base, packages, current = {}, {}, None
    for raw in output.splitlines():
        if ' = ' not in raw:
            continue
        key, value = raw.strip().split(' = ', 1)
        if key == 'pkgname':
            current = packages.setdefault(value, {k: list(v) for k, v in base.items()})
        else:
            (base if current is None else current).setdefault(key, []).append(value)
    return packages


def setUpModule():
    # Pre-warm the read-only .SRCINFO cache in parallel across available CPUs.
    _makepkg_library()
    unique = list(dict.fromkeys([*NAMES, 'omarchy-steam-fex', 'omarchy-mac-boot', 'omarchy-mac']))
    with concurrent.futures.ThreadPoolExecutor(max_workers=_cpu_limit()) as pool:
        list(pool.map(srcinfo, unique))


def tearDownModule():
    global _FAST_LIB_DIR, _FAST_LIB_TMP
    if _FAST_LIB_TMP:
        shutil.rmtree(_FAST_LIB_TMP, ignore_errors=True)
    _FAST_LIB_DIR = None
    _FAST_LIB_TMP = None


class EdgeMetadataTests(unittest.TestCase):
    def test_runtime_only_dependencies_remain_in_packages_not_build_environments(self):
        expected = {
            'aura': ['aurora-scripts>=20261023-4', 'uboot-aurora'],
            'm1n1-aurora': ['aurora-scripts>=20260127.1', 'uboot-asahi'],
            'aurora-fwextract': ['python', 'aurora-scripts', 'lzfse'],
            'omarchy-steam-fex': ['bash', 'coreutils', 'python', 'steam', 'fex-emu',
                                  'fex-emu-steam>=2611.1.r20261221.61aa5d55ce-1',
                                  'aurora-userpages', 'mesa-aurora-fex-guest'],
            'aurora-audio': ['alsa-ucm-conf-aurora>=10.aurora5', 'pipewire-audio', 'wireplumber',
                             'bankstown', 'lsp-plugins-lv2', 'triforce-lv2>=0.2.0',
                             'speakersafetyd', 'speakerguardd'],
            'omarchy-aurora-firmware': ['bash', 'iw', 'kmod', 'omarchy-mac-boot',
                                       'wireless-regdb', 'linux-aurora>=7.1.12.aurora5'],
        }
        for name, dependencies in expected.items():
            with self.subTest(package=name):
                self.assertEqual(srcinfo(name)[name]['depends'], dependencies)
                build_dependencies = subprocess.check_output(
                    ['bash', '-c', 'source "$1"; printf "%s\\n" "${depends[@]}"',
                     'fixture', str(ROOT / 'pkgbuilds' / name / 'PKGBUILD')], text=True)
                self.assertEqual(build_dependencies.strip(), '')

    def test_local_kernel_and_firmware_inputs_match_recipe_checksums(self):
        for name in ('linux-aurora', 'mesa-aurora', 'mesa-aurora-fex-guest', 'aurora-flatpak-gl', 'fex-emu', 'omarchy-aurora-firmware'):
            package = next(iter(srcinfo(name).values()))
            sources, digests = package['source'], package['sha256sums']
            self.assertEqual(len(sources), len(digests))
            for source, digest in zip(sources, digests):
                if '://' not in source:
                    with self.subTest(package=name, source=source):
                        actual = hashlib.sha256((ROOT / 'pkgbuilds' / name / source).read_bytes()).hexdigest()
                        self.assertEqual(actual, digest)

    def test_canonical_names_and_previous_draft_upgrades(self):
        for name in NAMES:
            for canonical in srcinfo(name):
                self.assertNotIn('asahi', canonical)
        for new, old in [('aurora-audio', 'asahi-audio-aurora'),
                         ('alsa-ucm-conf-aurora', 'alsa-ucm-conf-asahi-aurora'),
                         ('vulkan-aurora', 'vulkan-asahi-aurora')]:
            package = srcinfo('mesa-aurora' if new == 'vulkan-aurora' else new)[new]
            for field in ['conflicts', 'replaces']:
                self.assertIn(old, package[field])
            self.assertTrue(any(p.startswith(old + '=') for p in package['provides']))

    def test_no_automatic_source_tracking(self):
        # Aurora's own recipes are pinned by hand. The asahi-alarm imports follow
        # their upstreams, but every bump waits for the owner as a draft PR.
        for name in NAMES:
            with self.subTest(name=name):
                value = json.loads((ROOT / 'pkgbuilds' / name / '.omarchy/package.json').read_text())
                self.assertEqual(value['source'], 'local')
                self.assertNotIn('release_ring', value)
                self.assertNotIn('auto_merge', value)
                if name in REVIEWED:
                    self.assertNotIn('sync', value)
                    self.assertIs(value['review'], True)
                    self.assertIn('watch', value['upstream'])
                else:
                    self.assertFalse(value['sync'])

    def test_asahi_alarm_imports_take_over_installed_packages(self):
        # [omarchy] is listed first, so a renamed import replaces the asahi-alarm package.
        # fex-emu is renamed only because package names here are lower case.
        for new, old in [('aurora-scripts', 'asahi-scripts'), ('aurora-fwextract', 'asahi-fwextract'),
                         ('fex-emu', 'FEX-Emu')]:
            with self.subTest(package=new):
                package = srcinfo(new)[new]
                self.assertIn(old + '=' + package['pkgver'][0], package['provides'])
                self.assertEqual(package['conflicts'], [old])
                self.assertEqual(package['replaces'], [old])
        for name, asahi_alarm in [('aurora-scripts', '20261023-1'), ('aurora-fwextract', '0.9.2-1'),
                                  ('fex-emu', '2604-1')]:
            with self.subTest(package=name):
                package = srcinfo(name)[name]
                new = package['pkgver'][0] + '-' + package['pkgrel'][0]
                self.assertGreaterEqual(int(subprocess.check_output(['vercmp', new, asahi_alarm], text=True)), 0)
        for name in ('aura', 'm1n1-aurora', 'omarchy-mac-boot'):
            with self.subTest(package=name):
                depends = srcinfo(name)[name]['depends']
                self.assertTrue([d for d in depends if d.startswith('aurora-scripts>=')], depends)
                self.assertFalse([d for d in depends if d.startswith('asahi-scripts')])
        for name in ('omarchy-mac', 'omarchy-mac-boot'):
            with self.subTest(package=name):
                self.assertNotIn('asahi-alarm-keyring', srcinfo(name)[name]['depends'])
        for name in ('aurora-scripts', 'aurora-fwextract', 'lzfse'):
            with self.subTest(package=name):
                self.assertIn('install -Dm644', (ROOT / 'pkgbuilds' / name / 'PKGBUILD').read_text())
                self.assertIn('/usr/share/licenses/$pkgname/LICENSE', (ROOT / 'pkgbuilds' / name / 'PKGBUILD').read_text())

    def test_fex_emu_declares_the_libraries_its_tools_link(self):
        packages = srcinfo('fex-emu')
        package = packages['fex-emu']
        for dep in ('xxhash', 'fmt', 'erofsfuse', 'squashfuse', 'fex-emu-rootfs-arch>=20261012-1', 'util-linux'):
            self.assertIn(dep, package['depends'])
        self.assertNotIn('muvm', package['depends'])
        self.assertNotIn('qt6-declarative', package['depends'])
        self.assertTrue(any(o.startswith('qt6-declarative: FEXConfig') for o in package['optdepends']))
        self.assertEqual(package['backup'], ['usr/share/fex-emu/Config.json'])
        # Must sort strictly above edge's upstream FEX-2611.1-1 without an epoch.
        self.assertNotIn('epoch', package)
        new = package['pkgver'][0] + '-' + package['pkgrel'][0]
        self.assertGreater(int(subprocess.check_output(['vercmp', new, '2611.1-1'], text=True)), 0)
        # Split Steam compatibility tool package shares the Apple Silicon group.
        steam_tool = packages['fex-emu-steam']
        self.assertEqual(steam_tool['groups'], ['omarchy-platform-apple-silicon'])
        # Runtime-only depends stay inside package_fex-emu(), not build scope.
        build_depends = subprocess.check_output(
            ['bash', '-c', 'source "$1"; printf "%s\\n" "${depends[@]}"',
             'fixture', str(ROOT / 'pkgbuilds/fex-emu/PKGBUILD')], text=True)
        self.assertEqual(build_depends.strip(), '')

    def test_steam_launcher_paths_match_the_packages_that_install_them(self):
        pkgbuilds = ROOT / 'pkgbuilds'
        for script, pattern, package in [
            ('omarchy-launch-steam', r'STEAM_GAME_LAUNCH_SHELL=(/\S+)', 'omarchy-steam-fex'),
            ('omarchy-steam-launch-shell', r'AURORA_FEX_STEAM_TOOL:-(/[^}]+)', 'fex-emu'),
        ]:
            with self.subTest(script=script):
                path = re.search(pattern, (pkgbuilds / 'omarchy-steam-fex' / script).read_text())[1]
                self.assertIn(f'"$pkgdir{path}"', (pkgbuilds / package / 'PKGBUILD').read_text())

    def test_fex_emu_rootfs_arch_upgrades_asahi_alarm_without_muvm(self):
        package = srcinfo('fex-emu-rootfs-arch')['fex-emu-rootfs-arch']
        self.assertNotIn('epoch', package)
        new = package['pkgver'][0] + '-' + package['pkgrel'][0]
        self.assertGreater(int(subprocess.check_output(['vercmp', new, '20260318-1'], text=True)), 0)
        self.assertEqual(package.get('depends', []), [])
        self.assertNotIn('depends_aarch64', package)
        for field in ['provides', 'conflicts', 'replaces']:
            self.assertNotIn(field, package)
        self.assertEqual(len(package['source']), 1)
        self.assertTrue(package['source'][0].startswith(f"fex-emu-rootfs-arch-{package['pkgver'][0]}.erofs.xz::"))
        self.assertEqual(len(package['sha256sums']), 1)
        self.assertRegex(package['sha256sums'][0], r'^[0-9a-f]{64}$')

    def test_stock_names_are_provided_but_never_replaced(self):
        # A replaces= on a stock name swaps it on every machine using [omarchy],
        # including Qualcomm and generic aarch64 ones, at their next update.
        for new, old in [('mesa-aurora', 'mesa'), ('vulkan-aurora', 'vulkan-asahi')]:
            base = 'mesa-aurora' if new.startswith('vulkan-') else new
            package = srcinfo(base)[new]
            self.assertIn(old, package['conflicts'])
            self.assertNotIn(old, package.get('replaces', []))
            if old != 'm1n1-aurora':
                self.assertTrue(any(p.startswith(old + '=') for p in package['provides']))

    def test_asahi_alarm_only_names_are_replaced(self):
        # Only asahi-alarm carried these names, so only Macs that used it have
        # them. Without replaces= they stay installed as foreign packages that
        # never update once asahi-alarm is dropped.
        for new, old in [('aurora-bless', 'asahi-bless'),
                         ('aurora-audio', 'asahi-audio'),
                         ('alsa-ucm-conf-aurora', 'alsa-ucm-conf-asahi')]:
            package = srcinfo(new)[new]
            self.assertIn(old, package['conflicts'])
            self.assertIn(old, package['replaces'])
            self.assertTrue(any(p.startswith(old + '=') for p in package['provides']))

    def test_uboot_aurora_replaces_stock_uboot(self):
        # aura depends on uboot-aurora by name, so every Mac moving to aura
        # swaps U-Boot. Without replaces= pacman asks to remove uboot-asahi with
        # no as the default and --noconfirm stops the update. Only Apple
        # Silicon machines have uboot-asahi installed.
        package = srcinfo('uboot-aurora')['uboot-aurora']
        self.assertIn('uboot-asahi', package['conflicts'])
        self.assertIn('uboot-asahi', package['replaces'])
        self.assertTrue(any(p.startswith('uboot-asahi=') for p in package['provides']))
        self.assertIn('uboot-aurora', srcinfo('aura')['aura']['depends'])

    def test_asahi_alarm_imports_upgrade_in_place(self):
        # The [omarchy] build must win by version alone: same name, same pkgver,
        # higher pkgrel, and no relations that would touch other machines.
        for name, old in ASAHI_ALARM_IMPORTS.items():
            with self.subTest(package=name):
                package = srcinfo(name)[name]
                self.assertNotIn('epoch', package)
                # At least asahi-alarm's pkgver: a reviewed bump may move past it.
                self.assertGreaterEqual(int(subprocess.check_output(['vercmp', package['pkgver'][0], old.split('-')[0]], text=True)), 0)
                new = package['pkgver'][0] + '-' + package['pkgrel'][0]
                self.assertGreater(int(subprocess.check_output(['vercmp', new, old], text=True)), 0)
                for field in ['provides', 'conflicts', 'replaces']:
                    self.assertNotIn(field, package)
        triforce = srcinfo('triforce-lv2')['triforce-lv2']['pkgver'][0]
        self.assertGreaterEqual(int(subprocess.check_output(['vercmp', triforce, '0.2.0'], text=True)), 0)

    def test_speakersafetyd_unit_stays_where_its_drop_in_and_preset_expect(self):
        # speakerguardd's drop-in and omarchy-mac's preset name this unit path.
        recipe = (ROOT / 'pkgbuilds' / 'speakersafetyd' / 'PKGBUILD').read_text()
        self.assertIn('UNITDIR=/usr/lib/systemd/system', recipe)
        guard = (ROOT / 'pkgbuilds' / 'speakerguardd' / 'PKGBUILD').read_text()
        self.assertIn('"$pkgdir/usr/lib/systemd/system/speakersafetyd.service.d/50-j700-guard.conf"', guard)

    def test_headers_provide_linux_headers(self):
        packages = srcinfo('linux-aurora')
        kernel = packages['linux-aurora']
        headers = packages['linux-aurora-headers']
        ver = kernel['pkgver'][0]
        recipe = (ROOT / 'pkgbuilds' / 'linux-aurora' / 'PKGBUILD').read_text()
        aura_floor = next(line.split('=', 1)[1] for line in recipe.splitlines()
                          if line.startswith('_aura_version='))
        self.assertGreaterEqual(
            int(subprocess.check_output(['vercmp', aura_floor, '1.0.0b13'], text=True)),
            0,
        )
        aura_pkg = srcinfo('aura')['aura']
        aura_epoch = f"{aura_pkg['epoch'][0]}:" if 'epoch' in aura_pkg else ''
        aura_ver = f"{aura_epoch}{aura_pkg['pkgver'][0]}-{aura_pkg['pkgrel'][0]}"
        self.assertGreaterEqual(
            int(subprocess.check_output(['vercmp', aura_ver, aura_floor], text=True)),
            0,
        )
        m1n1_pkg = srcinfo('m1n1-aurora')['m1n1-aurora']
        self.assertFalse(any(p == 'aura' or p.startswith('aura=') for p in m1n1_pkg.get('provides', [])))
        self.assertEqual(kernel['pkgdesc'], ['The AArch64 Apple Silicon (Aurora kernel) kernel and modules'])
        self.assertEqual(
            headers['pkgdesc'],
            ['Headers and scripts for building modules for the AArch64 Apple Silicon (Aurora kernel) kernel'],
        )
        self.assertCountEqual(
            kernel['depends'],
            ['coreutils', 'kmod', 'initramfs', f'aura>={aura_floor}'],
        )
        self.assertCountEqual(
            kernel['optdepends'],
            [
                'crda: to set the correct wireless channels of your country',
                'linux-firmware: firmware images needed for some devices',
                'python: extract-mesa-calibration, for Touch ID',
            ],
        )
        self.assertCountEqual(
            kernel['provides'],
            ['WIREGUARD-MODULE', f'linux-asahi={ver}'],
        )
        self.assertEqual(headers['depends'], ['pahole', 'clang', 'lld', 'llvm'])
        self.assertCountEqual(
            headers['provides'],
            ['LINUX-HEADERS', f'linux-asahi-headers={ver}'],
        )
        self.assertEqual(headers['conflicts'], ['linux-asahi-headers'])

    def test_kernel_replaces_stock_asahi_kernel_and_loader(self):
        # omarchy-mac pulls mesa-aurora onto every Mac, and its GPU driver needs
        # this kernel. A conflict alone asks "Remove linux-asahi? [y/N]" and
        # --noconfirm stops the update (omarchy-update-system-pkgs); replaces=
        # defaults to yes, so the update swaps the kernel and its headers.
        srcinfos = srcinfo('linux-aurora')
        kernel, headers = srcinfos['linux-aurora'], srcinfos['linux-aurora-headers']
        self.assertEqual(kernel['replaces'], ['linux-asahi'])
        self.assertEqual(headers['replaces'], ['linux-asahi-headers'])
        for package, old in [(kernel, 'linux-asahi'), (headers, 'linux-asahi-headers')]:
            self.assertIn(old, package['conflicts'])
            self.assertTrue(any(p.startswith(old + '=') for p in package['provides']))
        # The kernel depends on aura, which takes over from the stock m1n1 in the
        # same transaction; uboot-aurora (an aura dependency) replaces uboot-asahi.
        aura = srcinfo('aura')['aura']
        self.assertIn('m1n1', aura['replaces'])
        self.assertIn('m1n1', aura['conflicts'])
        self.assertTrue(any(p.startswith('m1n1=') for p in aura['provides']))
        # Declining the kernel replace, or IgnorePkg=linux-asahi, must not leave
        # aura on the stock kernel. The kernel's own provides=linux-asahi=7.3.0.*
        # is not below 7.3.0, so the normal swap is not a conflict.
        self.assertIn('linux-asahi<7.3.0', aura['conflicts'])
        provided = next(p for p in kernel['provides'] if p.startswith('linux-asahi='))
        self.assertGreaterEqual(
            int(subprocess.check_output(['vercmp', provided.split('=', 1)[1], '7.3.0'], text=True)), 0)
        self.assertTrue(any(d.startswith('aura>=') for d in kernel['depends']))
        self.assertIn('uboot-aurora', aura['depends'])
        self.assertIn('uboot-asahi', srcinfo('uboot-aurora')['uboot-aurora']['replaces'])

    def test_kernel_and_platform_hold_mesa_to_the_aurora_gpu_driver(self):
        # The 7.3 kernel names its GPU driver "aurora": stock mesa and older
        # mesa-aurora have no aurora_dri.so and leave a black screen.
        mesa = srcinfo('mesa-aurora')['mesa-aurora']
        built = mesa['epoch'][0] + ':' + mesa['pkgver'][0]
        recipe = (ROOT / 'pkgbuilds' / 'linux-aurora' / 'PKGBUILD').read_text()
        floor = next(line.split('=', 1)[1] for line in recipe.splitlines()
                     if line.startswith('_mesa_version='))
        self.assertGreaterEqual(int(subprocess.check_output(['vercmp', built, floor], text=True)), 0)
        # A floor as a conflict, so a headless install does not pull Mesa, omarchy-mac, or audio in.
        aura_floor = next(line.split('=', 1)[1] for line in recipe.splitlines()
                          if line.startswith('_aura_version='))
        omarchy_mac_floor = next(
            (line.split('=', 1)[1] for line in recipe.splitlines()
             if line.startswith('_omarchy_mac_version=')),
            None,
        )
        alsa_ucm_floor = next(
            (line.split('=', 1)[1] for line in recipe.splitlines()
             if line.startswith('_alsa_ucm_version=')),
            None,
        )
        aurora_audio_floor = next(
            (line.split('=', 1)[1] for line in recipe.splitlines()
             if line.startswith('_aurora_audio_version=')),
            None,
        )
        expected_conflicts = ['linux-asahi', f'mesa-aurora<{floor}', f'vulkan-aurora<{floor}']
        needs_train1_floors = int(
            subprocess.check_output(['vercmp', aura_floor, '1.0.0b20'], text=True)
        ) >= 0
        if needs_train1_floors:
            self.assertIsNotNone(omarchy_mac_floor)
            self.assertIsNotNone(alsa_ucm_floor)
            self.assertIsNotNone(aurora_audio_floor)
            aura_pkg = srcinfo('aura')['aura']
            aura_epoch = f"{aura_pkg['epoch'][0]}:" if 'epoch' in aura_pkg else ''
            aura_ver = f"{aura_epoch}{aura_pkg['pkgver'][0]}-{aura_pkg['pkgrel'][0]}"
            self.assertGreaterEqual(
                int(subprocess.check_output(['vercmp', aura_ver, f'{aura_floor}-1'], text=True)),
                0,
            )
            expected_conflicts.append(f'aura<{aura_floor}-1')
        if omarchy_mac_floor is not None:
            omarchy_mac = srcinfo('omarchy-mac')['omarchy-mac']
            omarchy_mac_ver = f"{omarchy_mac['pkgver'][0]}-{omarchy_mac['pkgrel'][0]}"
            self.assertGreaterEqual(
                int(subprocess.check_output(['vercmp', omarchy_mac_ver, omarchy_mac_floor], text=True)),
                0,
            )
            expected_conflicts.append(f'omarchy-mac<{omarchy_mac_floor}')
        if alsa_ucm_floor is not None:
            alsa_ucm = srcinfo('alsa-ucm-conf-aurora')['alsa-ucm-conf-aurora']
            alsa_ucm_ver = f"{alsa_ucm['pkgver'][0]}-{alsa_ucm['pkgrel'][0]}"
            self.assertGreaterEqual(
                int(subprocess.check_output(['vercmp', alsa_ucm_ver, alsa_ucm_floor], text=True)),
                0,
            )
            expected_conflicts.append(f'alsa-ucm-conf-aurora<{alsa_ucm_floor}')
        if aurora_audio_floor is not None:
            aurora_audio = srcinfo('aurora-audio')['aurora-audio']
            aurora_audio_ver = f"{aurora_audio['pkgver'][0]}-{aurora_audio['pkgrel'][0]}"
            self.assertGreaterEqual(
                int(subprocess.check_output(['vercmp', aurora_audio_ver, aurora_audio_floor], text=True)),
                0,
            )
            expected_conflicts.append(f'aurora-audio<{aurora_audio_floor}')
        kernel = srcinfo('linux-aurora')['linux-aurora']
        self.assertCountEqual(kernel['conflicts'], expected_conflicts)
        depends = srcinfo('omarchy-mac')['omarchy-mac']['depends']
        self.assertIn('mesa-aurora>=' + floor, depends)
        self.assertIn('vulkan-aurora>=' + floor, depends)
        self.assertIn('opencl-aurora', depends)
        self.assertNotIn('vulkan-asahi', depends)

    def test_kernel_ships_the_calibration_extractor_beside_aurora_touchid(self):
        # The extractor is installed from the kernel's own tree. Its path must stay
        # clear of aurora-touchid's copy so both packages can be installed at once.
        recipe = (ROOT / 'pkgbuilds' / 'linux-aurora' / 'PKGBUILD').read_text()
        self.assertIn('install -Dm755 tools/aurora-sep/extract-mesa-calibration.py', recipe)
        self.assertIn('"$pkgdir/usr/lib/linux-aurora/extract-mesa-calibration"', recipe)
        self.assertNotIn('/usr/lib/aurora-touchid/', recipe)
        self.assertIn('python -I tools/aurora-sep/tests/test_extract_mesa_calibration.py', recipe)
        self.assertIn('python: extract-mesa-calibration, for Touch ID', recipe)

    def test_aurora_userpages_matches_linux_aurora_pin_and_omits_grub_hook(self):
        # Standalone aurora-userpages stays pinned to linux-aurora's exact
        # commit/version while leaving user4k=on bootloader setup to omarchy-mac-boot.
        kernel = srcinfo('linux-aurora')['linux-aurora']
        helper = srcinfo('aurora-userpages')['aurora-userpages']
        self.assertEqual(helper['pkgver'], kernel['pkgver'])
        self.assertEqual(helper['arch'], ['aarch64'])
        self.assertEqual(helper['depends'], ['glibc'])
        self.assertNotIn('replaces', helper)
        self.assertNotIn('install', helper)
        k_git = next(s for s in kernel['source'] if '#commit=' in s)
        u_git = next(s for s in helper['source'] if '#commit=' in s)
        self.assertEqual(u_git.split('#commit=', 1)[1], k_git.split('#commit=', 1)[1])
        u_dir = ROOT / 'pkgbuilds/aurora-userpages'
        u_recipe = (u_dir / 'PKGBUILD').read_text()
        u_code = '\n'.join(l for l in u_recipe.splitlines() if not l.lstrip().startswith('#'))
        self.assertNotIn('grub.d', u_code)
        self.assertNotIn('grub-mkconfig', u_code)
        self.assertFalse(list(u_dir.glob('*.hook')))
        self.assertFalse([p for p in u_dir.iterdir() if 'grub' in p.name.lower()])

    def test_every_recipe_is_apple_silicon_only(self):
        for name in NAMES:
            for package in srcinfo(name).values():
                self.assertEqual(package['groups'], ['omarchy-platform-apple-silicon'])

    def test_mesa_follows_llvm_by_soname_and_only_rusticl_links_spirv_tools(self):
        # llvmpipe and Rusticl link the system LLVM. Both packages depend on
        # 'libLLVM.so', which makepkg versions from the NEEDED soname, so an
        # LLVM major bump blocks the upgrade instead of breaking either driver.
        # SPIRV-Tools has no versioned soname, so only OpenCL may follow it.
        packages = srcinfo('mesa-aurora')
        self.assertEqual(sorted(packages), ['mesa-aurora', 'opencl-aurora', 'vulkan-aurora'])
        for name, package in packages.items():
            if name != 'opencl-aurora':
                self.assertNotIn('spirv-tools', package['depends'])
            self.assertNotIn('llvm-libs', package['depends'])
        for name in ('mesa-aurora', 'opencl-aurora'):
            self.assertEqual([d for d in packages[name]['depends'] if d.startswith('libLLVM')],
                             ['libLLVM.so'])
        self.assertFalse([d for d in packages['vulkan-aurora']['depends'] if d.startswith('libLLVM')])
        opencl = packages['opencl-aurora']
        mesa = packages['mesa-aurora']
        self.assertIn(f"mesa-aurora={mesa['epoch'][0]}:{mesa['pkgver'][0]}-{mesa['pkgrel'][0]}",
                      opencl['depends'])
        self.assertIn('clang-libs', opencl['depends'])
        self.assertNotIn('clang', opencl['depends'])
        self.assertEqual(opencl['provides'], ['opencl-driver'])
        self.assertEqual(opencl['conflicts'], ['opencl-mesa'])

    def test_mesa_epoch_and_existing_neo_versions_upgrade(self):
        installed = {'mesa-aurora': '1:26.3.0_devel-932.a0bcbcb28528',
                     'linux-aurora': '7.1.12.aurora4-20261013.d08fd52e1619',
                     'speakerguardd': '0.1.0.aurora2-e03febfe52a5',
                     'aurora-audio': '4.1.aurora2-b2da7512e9bf',
                     'alsa-ucm-conf-aurora': '10.aurora2-e55107ad9ba2'}
        for name, old in installed.items():
            package = srcinfo(name)[name]
            prefix = package.get('epoch', ['0'])[0] + ':'
            new = prefix + package['pkgver'][0] + '-' + package['pkgrel'][0]
            self.assertGreater(int(subprocess.check_output(['vercmp', new, old], text=True)), 0)
        self.assertEqual(srcinfo('mesa-aurora')['mesa-aurora']['epoch'], ['1'])
        self.assertNotIn('epoch', srcinfo('linux-aurora')['linux-aurora'])

    def test_omacom_loader_migrates_only_downstream_providers(self):
        package = srcinfo('m1n1-aurora')['m1n1-aurora']
        # On edge, aura replaces m1n1-aurora; replacing it back would swap on every update.
        self.assertEqual(package['replaces'], ['m1n1-neo'])
        self.assertEqual(
            package['conflicts'],
            ['m1n1', 'aura', 'm1n1-neo', 'linux-aurora<7.2.11.aurora16', 'linux-aurora>=7.3.0'],
        )
        # The kernel floor is a conflict: linux-aurora depends on m1n1, so a dependency would loop.
        self.assertFalse(any(d.startswith('linux-aurora') for d in package['depends']))
        self.assertNotIn('install', package)
        version = package['pkgver'][0]
        self.assertGreater(int(subprocess.check_output(['vercmp', version, '1.6.1.aurora1'], text=True)), 0)
        self.assertGreaterEqual(int(subprocess.check_output(['vercmp', version, '1.6.1.aurora19'], text=True)), 0)
        self.assertIn('m1n1=' + version, package['provides'])
        self.assertEqual(package['url'], ['https://github.com/omacom/m1n1'])
        # Either U-Boot provider satisfies it; uboot-aurora's replaces= does the swap.
        self.assertIn('uboot-asahi', package['depends'])
        self.assertNotIn('uboot-aurora', package['depends'])
        uboot = srcinfo('uboot-aurora')['uboot-aurora']
        self.assertTrue(any(p.startswith('uboot-asahi=') for p in uboot['provides']))
        record = json.loads((ROOT / 'pkgbuilds/m1n1-aurora/build-qualification.json').read_text())
        self.assertIn('m1n1::git+https://github.com/omacom/m1n1.git#commit=' + record['source_commit'], package['source'])
        self.assertEqual(len(package['source']), len(package['sha256sums']))
        for source, digest in zip(package['source'], package['sha256sums']):
            if '://' not in source:
                self.assertEqual(hashlib.sha256((ROOT / 'pkgbuilds/m1n1-aurora' / source).read_bytes()).hexdigest(), digest)

    def test_aura_independent_version_satisfies_legacy_kernel_dependency(self):
        package = srcinfo('aura')['aura']
        compatibility = next(p.split('=', 1)[1] for p in package['provides'] if p.startswith('m1n1='))
        self.assertGreaterEqual(int(subprocess.check_output(['vercmp', compatibility, '1.6.1.aurora19'], text=True)), 0)
        for old in ['m1n1', 'm1n1-aurora', 'm1n1-neo']:
            self.assertIn(old, package['conflicts'])
        # The edge boot loader: a system update moves m1n1-aurora Macs to aura, and
        # aura has no monitor without the 7.3 kernel's CONFIG_ARM64_CTXR_EXECMEM.
        self.assertEqual(package['replaces'], ['m1n1', 'm1n1-aurora', 'm1n1-neo'])
        self.assertIn('linux-aurora<7.3.0', package['conflicts'])
        self.assertNotIn('aura', srcinfo('m1n1-aurora')['m1n1-aurora']['replaces'])

    def test_mesa_aurora_fex_guest_matches_mesa_aurora_lockstep(self):
        mesa = srcinfo('mesa-aurora')['mesa-aurora']
        guest = srcinfo('mesa-aurora-fex-guest')['mesa-aurora-fex-guest']
        self.assertEqual(guest['epoch'], mesa['epoch'])
        self.assertEqual(guest['pkgver'], mesa['pkgver'])
        self.assertEqual(guest['url'], mesa['url'])
        self.assertEqual(guest['arch'], ['aarch64'])
        self.assertEqual(guest['groups'], ['omarchy-platform-apple-silicon'])
        mesa_git = next(s for s in mesa['source'] if '#commit=' in s)
        guest_git = next(s for s in guest['source'] if '#commit=' in s)
        self.assertEqual(guest_git.split('#commit=', 1)[1], mesa_git.split('#commit=', 1)[1])
        # Pin epoch:pkgver without -pkgrel so host-only rebuild_on pkgrel bumps
        # of mesa-aurora do not break pacman -Syu for Steam users.
        exact = f"{mesa['epoch'][0]}:{mesa['pkgver'][0]}"
        self.assertEqual(guest['depends'], [f'mesa-aurora={exact}', f'vulkan-aurora={exact}', 'util-linux'])
        self.assertIn('fex-emu<2611.1.r20261207.f6abfc287b-2', guest['conflicts'])
        build_dependencies = subprocess.check_output(
            ['bash', '-c', 'source "$1"; printf "%s\\n" "${depends[@]}" "${conflicts[@]}"',
             'fixture', str(ROOT / 'pkgbuilds' / 'mesa-aurora-fex-guest' / 'PKGBUILD')], text=True)
        self.assertEqual(build_dependencies.strip(), '')
        service = (ROOT / 'pkgbuilds' / 'mesa-aurora-fex-guest' / 'aurora-fex-mesa.service').read_text()
        self.assertIn('ConditionPathIsDirectory=/usr/share/guestos/fex-mesa/usr/lib32', service)
        self.assertNotIn('ConditionPathExists=/usr/share/guestos/fex-mesa/graphics_provider.json', service)

    def test_aurora_flatpak_gl_matches_mesa_aurora_lockstep(self):
        mesa = srcinfo('mesa-aurora')['mesa-aurora']
        gl = srcinfo('aurora-flatpak-gl')['aurora-flatpak-gl']
        self.assertEqual(gl['epoch'], mesa['epoch'])
        self.assertEqual(gl['pkgver'], mesa['pkgver'])
        self.assertEqual(gl['url'], mesa['url'])
        self.assertEqual(gl['arch'], ['aarch64'])
        self.assertEqual(gl['groups'], ['omarchy-platform-apple-silicon'])
        exact = f"{mesa['epoch'][0]}:{mesa['pkgver'][0]}"
        self.assertEqual(
            gl['depends'],
            ['flatpak', 'python', 'linux-aurora>=7.3.0', f'mesa-aurora={exact}', f'vulkan-aurora={exact}'],
        )
        build_dependencies = subprocess.check_output(
            ['bash', '-c', 'source "$1"; printf "%s\\n" "${depends[@]}"',
             'fixture', str(ROOT / 'pkgbuilds' / 'aurora-flatpak-gl' / 'PKGBUILD')], text=True)
        self.assertEqual(build_dependencies.strip(), '')
        mesa_commit = next(s for s in mesa['source'] if '#commit=' in s).split('#commit=', 1)[1]
        recipe = (ROOT / 'pkgbuilds' / 'aurora-flatpak-gl' / 'PKGBUILD').read_text()
        gl_commit = next(line.split('=', 1)[1] for line in recipe.splitlines()
                         if line.startswith('_commit='))
        self.assertEqual(gl_commit, mesa_commit)
        for var in ('_flathub_platform_2608_commit', '_flathub_sdk_2608_commit', '_flathub_llvm22_2608_commit'):
            pin = next(line.split('=', 1)[1] for line in recipe.splitlines()
                       if line.startswith(f'{var}='))
            self.assertRegex(pin, r'^[0-9a-f]{64}$')
        manifest = (ROOT / 'pkgbuilds' / 'aurora-flatpak-gl' / 'org.freedesktop.Platform.GL.aurora.yml.in').read_text()
        self.assertIn('- -Dgallium-drivers=aurora,llvmpipe,zink', manifest)
        self.assertIn('- -Dvulkan-drivers=aurora,swrast', manifest)
        self.assertIn('url: https://github.com/omacom/mesa.git', manifest)
        self.assertIn("commit: '@COMMIT@'", manifest)
        self.assertNotIn('|| true', manifest)


if __name__ == '__main__':
    unittest.main()
