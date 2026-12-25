"""Unit tests for aurora-fex-rootfs, aurora-fex-provider-up, and fex-emu.install."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest

PKG_DIR = Path(__file__).resolve().parents[1]
HELPER = PKG_DIR / 'aurora-fex-rootfs'
PROVIDER_UP = PKG_DIR / 'aurora-fex-provider-up'
INSTALL = PKG_DIR / 'fex-emu.install'

OUR_OPTS = (
    'ro,nosuid,nodev,relatime,'
    'lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa,uuid=on'
)
EROFS_OUR_OPTS = (
    'ro,nosuid,nodev,relatime,'
    'lowerdir=/run/aurora-fex-mesa/layer:/usr/share/guestos/fex-mesa,uuid=on'
)
CUSTOM_EXT4_OPTS = 'rw,relatime'
CUSTOM_OVERLAY_DIFF_LOWER = (
    'ro,relatime,'
    'lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/srv/custom-rootfs'
)
CUSTOM_OVERLAY_WRITABLE = (
    'rw,relatime,'
    'lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa,'
    'upperdir=/tmp/upper,workdir=/tmp/work'
)

X86_64_ELF = b'\x7fELF\x02\x01' + b'\x00' * 12 + b'\x3e\x00' + b'\x00' * 44


def mnt(mid: int, parent: int, fstype: str = 'overlay', fsroot: str = '/', opts: str = OUR_OPTS):
    return {'id': mid, 'parent': parent, 'fstype': fstype, 'fsroot': fsroot, 'opts': opts}


class MockMountHarness:
    """File-backed state for stub mountpoint/findmnt/mount/umount/stat/systemctl/losetup."""

    def __init__(self, root: Path):
        self.root = root
        self.bin = root / 'bin'
        self.bin.mkdir()
        self.state_file = root / 'state.json'
        self.provider = root / 'provider'
        self.run_dir = root / 'run'
        self.fex_dir = self.run_dir / 'fex-emu'
        self.rootfs = self.fex_dir / 'rootfs'
        self.config = self.fex_dir / 'Config.json'
        self.managed_marker = self.fex_dir / '.aurora-managed-config'
        self.systemd_dir = self.run_dir / 'systemd' / 'system'
        self.binfmt_dir = root / 'proc' / 'sys' / 'fs' / 'binfmt_misc'
        self.proc_root = root / 'proc'
        self.lock_file = self.run_dir / 'aurora-fex-mesa.lock'
        self.tx_lock = self.run_dir / 'aurora-fex-mesa.tx-lock'
        self.state_upgrade = self.run_dir / 'aurora-fex-mesa.upgrade'
        self.provider.mkdir(parents=True)
        self.systemd_dir.mkdir(parents=True)
        self.binfmt_dir.mkdir(parents=True)
        self.state = {
            'chroot': False,
            'next_id': 500,
            'mounts': {},
            'devs': {
                str(self.provider): 100,
                str(self.rootfs): 1,
            },
            'busy_targets': [],
            'fail_bind': False,
            'fail_remount': False,
            'unmount_provider_on_bind': False,
            'race_foreign_mount_on_bind': False,
            'dir_dev_ino': {},
            'service_enabled': True,
            'service_active': False,
            'lower_active': False,
            'lower_what': '',
            'loop_back_files': {},
            'calls': [],
        }
        self._save()
        self._install_stubs()

    def _save(self):
        self.state_file.write_text(json.dumps(self.state), encoding='utf-8')

    def load(self):
        self.state = json.loads(self.state_file.read_text(encoding='utf-8'))
        return self.state

    def expected_config(self) -> str:
        return f'{{\n  "Config": {{\n    "RootFS": "{self.rootfs}"\n  }}\n}}\n'

    def write_managed_config(self):
        self.fex_dir.mkdir(parents=True, exist_ok=True)
        self.config.write_text(self.expected_config(), encoding='utf-8')
        st = self.config.stat()
        self.managed_marker.write_text(f'{st.st_dev}:{st.st_ino}\n', encoding='utf-8')

    def populate_usable_provider(self):
        (self.provider / '.aurora-mesa-commit').write_text('a6853addcd0\n', encoding='utf-8')
        lib = self.provider / 'usr' / 'lib'
        lib.mkdir(parents=True, exist_ok=True)
        (lib / 'ld-linux-x86-64.so.2').write_bytes(X86_64_ELF)
        (lib / 'libvulkan_aurora.so').write_bytes(X86_64_ELF)
        self.state['mounts'][str(self.provider)] = [mnt(100, 10)]
        self._save()

    def _write_stub(self, name: str, body: str):
        path = self.bin / name
        path.write_text(body, encoding='utf-8')
        path.chmod(0o755)

    def _install_stubs(self):
        self._write_stub('systemd-detect-virt', f"""#!/usr/bin/env python3
import json, sys
s = json.loads(open({str(self.state_file)!r}).read())
sys.exit(0 if s.get('chroot') else 1)
""")
        self._write_stub('mountpoint', f"""#!/usr/bin/env python3
import json, sys
target = sys.argv[-1]
s = json.loads(open({str(self.state_file)!r}).read())
sys.exit(0 if s['mounts'].get(target) else 1)
""")
        self._write_stub('findmnt', f"""#!/usr/bin/env python3
import json, sys
if '-M' not in sys.argv:
    sys.exit(2)
target = sys.argv[sys.argv.index('-M') + 1]
s = json.loads(open({str(self.state_file)!r}).read())
rows = s['mounts'].get(target, [])
if not rows:
    sys.exit(1)
for m in rows:
    print(f"{{m['id']}} {{m['parent']}} {{m['fstype']}} {{m['fsroot']}} {{m['opts']}}")
sys.exit(0)
""")
        self._write_stub('stat', f"""#!/usr/bin/env python3
import json, os, sys
fmt = sys.argv[sys.argv.index('-c') + 1] if '-c' in sys.argv else '%d'
target = sys.argv[-1]
s = json.loads(open({str(self.state_file)!r}).read())
if fmt == '%d:%i':
    override = s.get('dir_dev_ino', {{}}).get(target)
    if override:
        print(override)
    else:
        st = os.stat(target)
        print(f"{{st.st_dev}}:{{st.st_ino}}")
else:
    print(s['devs'].get(target, 1))
""")
        self._write_stub('losetup', f"""#!/usr/bin/env python3
import json, sys
dev = sys.argv[-1]
s = json.loads(open({str(self.state_file)!r}).read())
back = s.get('loop_back_files', {{}}).get(dev)
if not back:
    sys.exit(1)
print(back)
sys.exit(0)
""")
        self._write_stub('mount', f"""#!/usr/bin/env python3
import json, sys
path = {str(self.state_file)!r}
s = json.loads(open(path).read())
args = sys.argv[1:]
s['calls'].append(['mount'] + args)
if '--bind' in args:
    if s.get('fail_bind'):
        open(path, 'w').write(json.dumps(s))
        sys.exit(1)
    src, dst = args[-2], args[-1]
    if s.get('unmount_provider_on_bind'):
        s['mounts'].pop(src, None)
        s['devs'][src] = 1
    src_rows = s['mounts'].get(src, [])
    src_parents = {{m['parent'] for m in src_rows}}
    top = next((m for m in src_rows if m['id'] not in src_parents), None)
    dst_rows = s['mounts'].setdefault(dst, [])
    dst_parents = {{m['parent'] for m in dst_rows}}
    dst_top = next((m for m in dst_rows if m['id'] not in dst_parents), None)
    new_id = s['next_id']
    s['next_id'] = new_id + 1
    parent_id = dst_top['id'] if dst_top else 10
    dst_rows.append({{
        'id': new_id,
        'parent': parent_id,
        'fstype': top['fstype'] if top else 'ext4',
        'fsroot': top['fsroot'] if top else '/usr/share/guestos/aurora-fex-mesa',
        'opts': top['opts'] if top else 'ro,relatime',
    }})
    s['devs'][dst] = s['devs'].get(src, 100)
    if top is None:
        import os as _os
        st = _os.stat(src)
        s.setdefault('dir_dev_ino', {{}})[dst] = f"{{st.st_dev}}:{{st.st_ino}}"
    if s.get('race_foreign_mount_on_bind'):
        fid = s['next_id']
        s['next_id'] = fid + 1
        dst_rows.append({{
            'id': fid,
            'parent': new_id,
            'fstype': 'ext4',
            'fsroot': '/',
            'opts': 'rw,relatime',
        }})
        s.setdefault('dir_dev_ino', {{}})[dst] = '999:999'
elif '-o' in args and 'remount' in args[args.index('-o') + 1]:
    if s.get('fail_remount'):
        open(path, 'w').write(json.dumps(s))
        sys.exit(1)
open(path, 'w').write(json.dumps(s))
sys.exit(0)
""")
        self._write_stub('umount', f"""#!/usr/bin/env python3
import json, sys
path = {str(self.state_file)!r}
s = json.loads(open(path).read())
lazy = '-l' in sys.argv[1:]
target = sys.argv[-1]
s['calls'].append(['umount'] + sys.argv[1:])
rows = s['mounts'].get(target, [])
if not rows or (not lazy and target in s.get('busy_targets', [])):
    open(path, 'w').write(json.dumps(s))
    sys.exit(1)
parents = {{m['parent'] for m in rows}}
top = next((m for m in rows if m['id'] not in parents), None)
if top is None:
    open(path, 'w').write(json.dumps(s))
    sys.exit(1)
rows.remove(top)
if not rows:
    s['mounts'].pop(target, None)
    s['devs'][target] = 1
open(path, 'w').write(json.dumps(s))
sys.exit(0)
""")
        self._write_stub('systemctl', f"""#!/usr/bin/env python3
import json, sys
path = {str(self.state_file)!r}
s = json.loads(open(path).read())
args = [a for a in sys.argv[1:] if a not in ('-q', '--no-reload')]
s['calls'].append(['systemctl'] + sys.argv[1:])
cmd = args[0] if args else ''
unit = args[-1] if len(args) > 1 else ''
rc = 0
if cmd == 'is-enabled':
    rc = 0 if s.get('service_enabled') else 1
elif cmd == 'is-active':
    if 'fex' in unit and unit.endswith('.mount'):
        rc = 0 if s.get('lower_active') else 3
    else:
        rc = 0 if s.get('service_active') else 3
elif cmd == 'start':
    s['service_active'] = True
elif cmd == 'stop':
    s['service_active'] = False
    if any(a.endswith('.mount') for a in args[1:]):
        s['lower_active'] = False
elif cmd == 'show':
    print(s.get('lower_what', ''))
open(path, 'w').write(json.dumps(s))
sys.exit(rc)
""")

    def run_helper(self):
        script = HELPER.read_text(encoding='utf-8')
        script = script.replace(
            'provider=/usr/share/guestos/aurora-fex-mesa',
            f'provider={shlex.quote(str(self.provider))}',
        )
        script = script.replace(
            'dir=/run/fex-emu',
            f'dir={shlex.quote(str(self.fex_dir))}',
        )
        script = script.replace(
            'lock_file=/run/aurora-fex-mesa.lock',
            f'lock_file={shlex.quote(str(self.lock_file))}',
        )
        script = script.replace(
            'tx_lock=/run/aurora-fex-mesa.tx-lock',
            f'tx_lock={shlex.quote(str(self.tx_lock))}',
        )
        script = script.replace(
            'proc_root=/proc',
            f'proc_root={shlex.quote(str(self.proc_root))}',
        )
        temp_script = self.root / 'aurora-fex-rootfs'
        temp_script.write_text(script, encoding='utf-8')
        temp_script.chmod(0o755)
        env = dict(os.environ, PATH=f'{self.bin}:{os.environ["PATH"]}')
        return subprocess.run(['sh', str(temp_script)], text=True, capture_output=True, env=env)

    def run_provider_up(self):
        script = PROVIDER_UP.read_text(encoding='utf-8')
        script = script.replace('/run/systemd/system', shlex.quote(str(self.systemd_dir)))
        script = script.replace(
            'tx_lock=/run/aurora-fex-mesa.tx-lock',
            f'tx_lock={shlex.quote(str(self.tx_lock))}',
        )
        script = re.sub(
            r'/usr/share/guestos/aurora-fex-mesa(?![-\w])',
            lambda _: shlex.quote(str(self.provider)),
            script,
        )
        script = script.replace('/usr/lib/fex-emu/aurora-fex-rootfs', 'true')
        temp_script = self.root / 'aurora-fex-provider-up'
        temp_script.write_text(script, encoding='utf-8')
        temp_script.chmod(0o755)
        env = dict(os.environ, PATH=f'{self.bin}:{os.environ["PATH"]}')
        return subprocess.run(['sh', str(temp_script)], text=True, capture_output=True, env=env)

    def run_install_fn(self, fn_name: str):
        script = INSTALL.read_text(encoding='utf-8')
        preamble = (
            f'_T_SYSTEMD={shlex.quote(str(self.systemd_dir))}\n'
            f'_T_BINFMT={shlex.quote(str(self.binfmt_dir))}\n'
            f'_T_ROOTFS={shlex.quote(str(self.rootfs))}\n'
            f'_T_CONFIG={shlex.quote(str(self.config))}\n'
            f'_T_MARKER={shlex.quote(str(self.managed_marker))}\n'
            f'_T_TX_LOCK={shlex.quote(str(self.tx_lock))}\n'
            f'_T_UPGRADE={shlex.quote(str(self.state_upgrade))}\n'
            f'_T_PROVIDER_UP={shlex.quote(str(self.bin / "fake-provider-up"))}\n'
        )
        self._write_stub('fake-provider-up', f"""#!/usr/bin/env python3
import json
path = {str(self.state_file)!r}
s = json.loads(open(path).read())
s['calls'].append(['aurora-fex-provider-up'])
open(path, 'w').write(json.dumps(s))
""")
        # Redirect /proc/sys/fs/binfmt_misc so running tests as root never mutates host binfmt_misc!
        script = script.replace('/proc/sys/fs/binfmt_misc', '"$_T_BINFMT"')
        script = script.replace('/run/systemd/system', '"$_T_SYSTEMD"')
        script = script.replace('/run/fex-emu/rootfs', '"$_T_ROOTFS"')
        script = script.replace('/run/fex-emu/Config.json', '"$_T_CONFIG"')
        script = script.replace('/run/fex-emu/.aurora-managed-config', '"$_T_MARKER"')
        script = script.replace('/run/aurora-fex-mesa.tx-lock', '"$_T_TX_LOCK"')
        script = script.replace('/run/aurora-fex-mesa.upgrade', '"$_T_UPGRADE"')
        script = script.replace('/usr/lib/fex-emu/aurora-fex-provider-up', '"$_T_PROVIDER_UP"')
        assert '/proc/sys/fs/binfmt_misc' not in script
        env = dict(os.environ, PATH=f'{self.bin}:{os.environ["PATH"]}')
        return subprocess.run(
            ['bash', '-c', f'{preamble}\n{script}\n{fn_name}\n'],
            text=True, capture_output=True, env=env,
        )


class AuroraFexRootfsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='fex test ')
        self.addCleanup(self.tmp.cleanup)
        self.h = MockMountHarness(Path(self.tmp.name))

    def test_start_binds_usable_provider_and_writes_config_and_inode_marker(self):
        self.h.populate_usable_provider()
        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        state = self.h.load()
        self.assertEqual(len(state['mounts'].get(str(self.h.rootfs), [])), 1)
        self.assertEqual(self.h.config.read_text(encoding='utf-8'), self.h.expected_config())
        st = self.h.config.stat()
        self.assertEqual(self.h.managed_marker.read_text(encoding='utf-8').strip(), f'{st.st_dev}:{st.st_ino}')

    def test_start_is_idempotent_when_same_provider_already_bound(self):
        self.h.populate_usable_provider()
        self.h.state['mounts'][str(self.h.rootfs)] = [mnt(200, 10)]
        self.h.state['devs'][str(self.h.rootfs)] = 100
        self.h._save()

        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        state = self.h.load()
        self.assertFalse(any(c[0] == 'umount' for c in state['calls']))
        self.assertFalse(any('--bind' in c for c in state['calls']))

    def test_stop_unmounts_our_binds_and_removes_our_config_and_marker(self):
        self.h.write_managed_config()
        self.h.state['mounts'][str(self.h.rootfs)] = [mnt(200, 10), mnt(201, 200)]
        self.h._save()

        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        state = self.h.load()
        self.assertNotIn(str(self.h.rootfs), state['mounts'])
        self.assertFalse(self.h.config.exists())
        self.assertFalse(self.h.managed_marker.exists())

    def test_stop_preserves_admin_custom_mounts_and_handwritten_config(self):
        cases = (
            mnt(200, 10, 'ext4', '/', CUSTOM_EXT4_OPTS),
            mnt(200, 10, 'overlay', '/', CUSTOM_OVERLAY_DIFF_LOWER),
            mnt(200, 10, 'overlay', '/', CUSTOM_OVERLAY_WRITABLE),
            mnt(200, 10, 'overlay', '/usr', OUR_OPTS),
        )
        for custom in cases:
            with self.subTest(mount=custom):
                tmp = tempfile.TemporaryDirectory(prefix='fex custom ')
                self.addCleanup(tmp.cleanup)
                h = MockMountHarness(Path(tmp.name))
                h.fex_dir.mkdir(parents=True, exist_ok=True)
                cfg = h.expected_config()
                h.config.write_text(cfg, encoding='utf-8')
                h.state['mounts'][str(h.rootfs)] = [custom]
                h._save()

                res = h.run_helper()
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn('non-Aurora mount', res.stderr)
                state = h.load()
                self.assertEqual(state['mounts'].get(str(h.rootfs)), [custom])
                self.assertFalse(any(c[0] == 'umount' for c in state['calls']))
                self.assertEqual(h.config.read_text(encoding='utf-8'), cfg)

    def test_stop_cleans_exact_managed_config_but_preserves_replaced_inode_on_foreign_mount(self):
        # Case 1: exact same inode written by Aurora -> cleaned even with foreign mount.
        self.h.write_managed_config()
        foreign = mnt(200, 10, 'ext4', '/', CUSTOM_EXT4_OPTS)
        self.h.state['mounts'][str(self.h.rootfs)] = [foreign]
        self.h._save()

        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.h.load()['mounts'].get(str(self.h.rootfs)), [foreign])
        self.assertFalse(self.h.config.exists())
        self.assertFalse(self.h.managed_marker.exists())

        # Case 2: stale marker records an old inode; admin replaced Config.json with a new
        # file (even with byte-identical JSON) -> replacement config is preserved and stale marker dropped.
        self.h.fex_dir.mkdir(parents=True, exist_ok=True)
        cfg = self.h.expected_config()
        self.h.config.write_text(cfg, encoding='utf-8')
        self.h.managed_marker.write_text('0:0\n', encoding='utf-8')  # mismatched dev:ino!

        res2 = self.h.run_helper()
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertEqual(self.h.config.read_text(encoding='utf-8'), cfg)
        self.assertFalse(self.h.managed_marker.exists())

    def test_stop_handles_moved_older_foreign_mount_on_top_of_newer_aurora_mount(self):
        self.h.fex_dir.mkdir(parents=True, exist_ok=True)
        self.h.config.write_text(self.h.expected_config(), encoding='utf-8')
        moved_foreign = mnt(50, 200, 'ext4', '/', CUSTOM_EXT4_OPTS)
        aurora_below = mnt(200, 10)
        self.h.state['mounts'][str(self.h.rootfs)] = [moved_foreign, aurora_below]
        self.h._save()

        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn('non-Aurora mount', res.stderr)
        state = self.h.load()
        self.assertEqual(state['mounts'].get(str(self.h.rootfs)), [moved_foreign, aurora_below])
        self.assertFalse(any(c[0] == 'umount' for c in state['calls']))

    def test_stop_pops_only_our_top_bind_above_admin_mount(self):
        self.h.write_managed_config()
        foreign = mnt(150, 10, 'ext4', '/', CUSTOM_EXT4_OPTS)
        aurora = mnt(200, 150)
        self.h.state['mounts'][str(self.h.rootfs)] = [foreign, aurora]
        self.h._save()

        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        state = self.h.load()
        self.assertEqual(state['mounts'].get(str(self.h.rootfs)), [foreign])
        self.assertEqual(len([c for c in state['calls'] if c[0] == 'umount']), 1)
        self.assertFalse(self.h.config.exists())

    def test_start_and_stop_preserve_custom_config_with_extra_keys(self):
        self.h.populate_usable_provider()
        self.h.fex_dir.mkdir(parents=True, exist_ok=True)
        custom_cfg = json.dumps({'Config': {'RootFS': str(self.h.rootfs), 'TSOEnabled': '1'}}) + '\n'
        self.h.config.write_text(custom_cfg, encoding='utf-8')

        res_start = self.h.run_helper()
        self.assertEqual(res_start.returncode, 0, res_start.stderr)
        self.assertIn('customized', res_start.stderr)
        self.assertEqual(self.h.config.read_text(encoding='utf-8'), custom_cfg)
        self.assertFalse(self.h.managed_marker.exists())

        self.h.load()
        self.h.state['mounts'].pop(str(self.h.provider), None)
        self.h._save()
        res_stop = self.h.run_helper()
        self.assertEqual(res_stop.returncode, 0, res_stop.stderr)
        self.assertNotIn(str(self.h.rootfs), self.h.load()['mounts'])
        self.assertEqual(self.h.config.read_text(encoding='utf-8'), custom_cfg)

    def test_start_refuses_subdirectory_bind_on_rootfs(self):
        self.h.populate_usable_provider()
        self.h.fex_dir.mkdir(parents=True, exist_ok=True)
        subdir_bind = mnt(200, 10, 'overlay', '/usr', OUR_OPTS)
        self.h.state['mounts'][str(self.h.rootfs)] = [subdir_bind]
        self.h.state['devs'][str(self.h.rootfs)] = 100
        self.h._save()

        res = self.h.run_helper()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('non-Aurora mount', res.stderr)
        self.assertEqual(self.h.load()['calls'], [])

    def test_provider_up_refreshes_loop_backed_erofs_mount(self):
        # Systemd reports /dev/loop0 as What for an active loop mount, and after
        # pacman replaces default.erofs the kernel appends " (deleted)" to BACK-FILE.
        for back_file in (
            '/usr/share/fex-emu/RootFS/default.erofs',
            '/usr/share/fex-emu/RootFS/default.erofs (deleted)',
        ):
            with self.subTest(back_file=back_file):
                tmp = tempfile.TemporaryDirectory(prefix='fex loop ')
                self.addCleanup(tmp.cleanup)
                h = MockMountHarness(Path(tmp.name))
                h.state['service_enabled'] = True
                h.state['service_active'] = True
                h.state['lower_active'] = True
                h.state['lower_what'] = '/dev/loop0'
                h.state['loop_back_files'] = {'/dev/loop0': back_file}
                h._save()

                res = h.run_provider_up()
                self.assertEqual(res.returncode, 0, res.stderr)
                calls = h.load()['calls']
                self.assertTrue(
                    any(c[:2] == ['systemctl', 'stop'] and 'usr-share-guestos-fex\\x2dmesa.mount' in c for c in calls),
                    calls,
                )
                self.assertTrue(any(c == ['systemctl', 'start', 'aurora-fex-mesa.service'] for c in calls), calls)

    def test_provider_up_and_install_respect_live_tx_lock_and_ignore_dead_lock(self):
        self.h.tx_lock.write_text(f'{os.getpid()} 0\n', encoding='utf-8')
        r1 = self.h.run_provider_up()
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(self.h.load()['calls'], [])

        r2 = self.h.run_install_fn('post_upgrade')
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(self.h.load()['calls'], [])

        self.h.tx_lock.write_text('999999 0\n', encoding='utf-8')
        r3 = self.h.run_install_fn('post_upgrade')
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertIn(['aurora-fex-provider-up'], self.h.load()['calls'])

    def test_post_remove_preserves_custom_config_and_foreign_mount(self):
        self.h.fex_dir.mkdir(parents=True, exist_ok=True)
        cfg = self.h.expected_config()
        self.h.config.write_text(cfg, encoding='utf-8')
        foreign = mnt(200, 10, 'overlay', '/', CUSTOM_OVERLAY_WRITABLE)
        self.h.state['mounts'][str(self.h.rootfs)] = [foreign]
        self.h._save()

        res = self.h.run_install_fn('post_remove')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.h.load()['mounts'].get(str(self.h.rootfs)), [foreign])
        self.assertEqual(self.h.config.read_text(encoding='utf-8'), cfg)

        self.h.write_managed_config()
        self.h.state['mounts'][str(self.h.rootfs)] = [mnt(200, 10)]
        self.h._save()
        res2 = self.h.run_install_fn('post_remove')
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertNotIn(str(self.h.rootfs), self.h.load()['mounts'])
        self.assertFalse(self.h.config.exists())
        self.assertFalse(self.h.managed_marker.exists())

    def test_start_refuses_bind_while_live_tx_lock_is_held(self):
        self.h.populate_usable_provider()
        self.h.write_managed_config()
        self.h.tx_lock.write_text(f'{os.getpid()} 0\n', encoding='utf-8')
        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn(str(self.h.rootfs), self.h.load()['mounts'])
        self.assertFalse(self.h.config.exists())

    def test_uncoordinated_provider_umount_before_bind_is_undone_and_never_publishes_config(self):
        self.h.populate_usable_provider()
        self.h.state['unmount_provider_on_bind'] = True
        self.h._save()

        res = self.h.run_helper()
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('was unmounted before', res.stderr)
        state = self.h.load()
        self.assertNotIn(str(self.h.rootfs), state['mounts'])
        self.assertFalse(self.h.config.exists())
        self.assertFalse(self.h.managed_marker.exists())
        self.assertTrue(any(c == ['umount', str(self.h.rootfs)] for c in state['calls']))

    def test_post_bind_verification_never_unmounts_concurrent_foreign_mount(self):
        self.h.populate_usable_provider()
        self.h.state['race_foreign_mount_on_bind'] = True
        self.h._save()

        res = self.h.run_helper()
        self.assertNotEqual(res.returncode, 0)
        state = self.h.load()
        self.assertFalse(any(c == ['umount', str(self.h.rootfs)] for c in state['calls']))
        self.assertEqual(state['mounts'][str(self.h.rootfs)][-1]['fstype'], 'ext4')
        self.assertFalse(self.h.config.exists())

    def test_helper_serializes_with_shared_provider_flock(self):
        import fcntl
        import threading
        import time

        self.h.populate_usable_provider()
        self.h.lock_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.h.lock_file, 'w', encoding='utf-8') as lockf:
            fcntl.flock(lockf.fileno(), fcntl.LOCK_EX)
            result_box = []

            def run_it():
                result_box.append(self.h.run_helper())

            t = threading.Thread(target=run_it)
            t.start()
            time.sleep(0.15)
            # Must still be waiting for the shared lock before mutating mounts.
            self.assertTrue(t.is_alive())
            self.h.state['mounts'].pop(str(self.h.provider), None)
            self.h._save()
            fcntl.flock(lockf.fileno(), fcntl.LOCK_UN)
            t.join(timeout=5)
            self.assertFalse(t.is_alive())

        res = result_box[0]
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn(str(self.h.rootfs), self.h.load()['mounts'])
        self.assertFalse(self.h.config.exists())

    def test_legacy_libvulkan_asahi_provider_remains_usable(self):
        self.h.populate_usable_provider()
        lib = self.h.provider / 'usr' / 'lib'
        (lib / 'libvulkan_aurora.so').unlink()
        (lib / 'libvulkan_asahi.so').write_bytes(X86_64_ELF)

        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        state = self.h.load()
        self.assertIn(str(self.h.rootfs), state['mounts'])
        self.assertTrue(self.h.config.exists())

    def test_rebind_detaches_busy_erofs_bind_without_stacking(self):
        self.h.populate_usable_provider()
        self.h.state['mounts'][str(self.h.provider)] = [mnt(200, 10, opts=EROFS_OUR_OPTS)]
        self.h.state['devs'][str(self.h.provider)] = 200
        self.h.state['mounts'][str(self.h.rootfs)] = [mnt(101, 10, opts=EROFS_OUR_OPTS)]
        self.h.state['devs'][str(self.h.rootfs)] = 100
        self.h.state['busy_targets'] = [str(self.h.rootfs)]
        self.h._save()

        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        state = self.h.load()
        self.assertEqual(len(state['mounts'].get(str(self.h.rootfs), [])), 1)
        self.assertEqual(state['devs'][str(self.h.rootfs)], 200)
        self.assertIn(['umount', '-l', str(self.h.rootfs)], state['calls'])
        self.assertTrue(self.h.config.exists())

    def test_stop_keeps_busy_erofs_bind_while_removing_config(self):
        self.h.write_managed_config()
        self.h.state['mounts'][str(self.h.rootfs)] = [mnt(101, 10, opts=EROFS_OUR_OPTS)]
        self.h.state['busy_targets'] = [str(self.h.rootfs)]
        self.h._save()

        res = self.h.run_helper()
        self.assertEqual(res.returncode, 0, res.stderr)
        state = self.h.load()
        self.assertEqual(len(state['mounts'].get(str(self.h.rootfs), [])), 1)
        self.assertNotIn(['umount', '-l', str(self.h.rootfs)], state['calls'])
        self.assertFalse(self.h.config.exists())


if __name__ == '__main__':
    unittest.main()
