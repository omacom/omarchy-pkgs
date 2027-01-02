"""Unit and real-pacman transaction tests for mesa-aurora-fex-guest lifecycle."""
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest

PKG_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PKG_DIR.parents[1]
FEX_DIR = REPO_ROOT / 'pkgbuilds' / 'fex-emu'
CTL = PKG_DIR / 'aurora-fex-mesa-ctl'
UPGRADE_HOOK = PKG_DIR / '60-aurora-fex-mesa-upgrade.hook'
REMOVE_HOOK = PKG_DIR / '60-aurora-fex-mesa-remove.hook'
POST_HOOK = PKG_DIR / '65-aurora-fex-mesa-post.hook'
SERVICE = PKG_DIR / 'aurora-fex-mesa.service'
INSTALL = PKG_DIR / 'mesa-aurora-fex-guest.install'

OUR_OPTS = (
    'ro,nosuid,nodev,relatime,'
    'lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa,uuid=on'
)
CUSTOM_EXT4_OPTS = 'rw,relatime'
CUSTOM_LAYER_OVERLAY_OPTS = (
    'ro,relatime,'
    'lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/srv/custom-rootfs'
)
SUBPATH_LAYER_OVERLAY_OPTS = (
    'ro,relatime,'
    'lowerdir=/usr/share/guestos/aurora-fex-mesa-layer/usr:/srv/custom-rootfs'
)
LOWERDIR_PLUS_OPTS = (
    'ro,relatime,'
    'lowerdir+=/usr/share/guestos/aurora-fex-mesa-layer'
)

# Exact -2 PreTransaction hook command shipped before -3, for migration testing.
LEGACY_V2_HOOK = (
    '[Trigger]\nOperation = Upgrade\nType = Package\nTarget = mesa-aurora-fex-guest\n\n'
    '[Action]\nDescription = Unmounting the Aurora FEX Mesa overlay for upgrade\n'
    'When = PreTransaction\nAbortOnFail\n'
    "Exec = /usr/bin/bash -c 'if command -v systemd-detect-virt >/dev/null 2>&1 && systemd-detect-virt --chroot --quiet; then exit 0; fi; test -d /run/systemd/system || exit 0; top_our_bind() { findmnt -n -o FSTYPE,OPTIONS -M /run/fex-emu/rootfs 2>/dev/null | tail -n 1 | grep -q \"^overlay .*lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:\"; }; any_our_bind() { findmnt -n -o FSTYPE,OPTIONS -M /run/fex-emu/rootfs 2>/dev/null | grep -q \"^overlay .*lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:\"; }; release_our_binds() { while top_our_bind; do umount /run/fex-emu/rootfs 2>/dev/null || break; done; }; clean_config() { grep -q \"\\\"/run/fex-emu/rootfs\\\"\" /run/fex-emu/Config.json 2>/dev/null && rm -f /run/fex-emu/Config.json || :; }; was_active=0; if systemctl -q is-active aurora-fex-mesa.service; then was_active=1; systemctl stop aurora-fex-mesa.service || exit 1; ! systemctl -q is-active aurora-fex-mesa.service || exit 1; fi; was_failed=0; systemctl -q is-failed aurora-fex-mesa.service && was_failed=1 || :; if (( was_active || was_failed )); then if mountpoint -q /usr/share/guestos/aurora-fex-mesa; then umount /usr/share/guestos/aurora-fex-mesa 2>/dev/null || :; fi; if ! mountpoint -q /usr/share/guestos/aurora-fex-mesa; then release_our_binds; fi; if mountpoint -q /usr/share/guestos/aurora-fex-mesa || any_our_bind; then echo \"FEX overlay or /run/fex-emu/rootfs bind is still busy; close running x86 programs before upgrading\" >&2; exit 1; fi; clean_config; systemctl reset-failed aurora-fex-mesa.service 2>/dev/null || :; if (( was_active )) || systemctl -q is-enabled aurora-fex-mesa.service 2>/dev/null; then touch /run/aurora-fex-mesa.upgrade; fi; elif mountpoint -q /usr/share/guestos/aurora-fex-mesa; then echo \"FEX overlay or /run/fex-emu/rootfs bind is mounted without an active service; unmount it before upgrading\" >&2; exit 1; elif any_our_bind; then release_our_binds; if any_our_bind; then echo \"FEX overlay or /run/fex-emu/rootfs bind is still busy; close running x86 programs before upgrading\" >&2; exit 1; fi; clean_config; if systemctl -q is-enabled aurora-fex-mesa.service 2>/dev/null; then touch /run/aurora-fex-mesa.upgrade; fi; fi'\n"
)


def mnt(mid: int, parent: int, fstype: str = 'overlay', fsroot: str = '/', opts: str = OUR_OPTS, source: str = 'overlay'):
    return {'id': mid, 'parent': parent, 'fstype': fstype, 'fsroot': fsroot, 'source': source, 'opts': opts}


class UpgradeHarness:
    """Simulated systemd + mount + /proc namespace environment."""

    def __init__(self, root: Path):
        self.root = root
        self.bin = root / 'bin'
        self.bin.mkdir()
        self.state_file = root / 'state.json'
        self.provider = root / 'provider'
        self.image = root / 'aurora-fex-mesa-layer.erofs'
        self.layer_dir: Path | None = None
        self.run_dir = root / 'run'
        self.fex_dir = self.run_dir / 'fex-emu'
        self.rootfs = self.fex_dir / 'rootfs'
        self.config = self.fex_dir / 'Config.json'
        self.managed_marker = self.fex_dir / '.aurora-managed-config'
        self.systemd_dir = self.run_dir / 'systemd' / 'system'
        self.unit_file = root / 'usr' / 'lib' / 'systemd' / 'system' / 'aurora-fex-mesa.service'
        self.lock_file = self.run_dir / 'aurora-fex-mesa.lock'
        self.tx_lock = self.run_dir / 'aurora-fex-mesa.tx-lock'
        self.state_upgrade = self.run_dir / 'aurora-fex-mesa.upgrade'
        self.state_active = self.run_dir / 'aurora-fex-mesa.upgrade-active'
        self.proc_root = root / 'proc'
        self.provider.mkdir(parents=True)
        self.fex_dir.mkdir(parents=True)
        self.systemd_dir.mkdir(parents=True)
        self.unit_file.parent.mkdir(parents=True)
        self.unit_file.write_text('[Unit]\n', encoding='utf-8')
        # Set up minimal fake /proc/self so cross-namespace scanning runs cleanly.
        (self.proc_root / 'self' / 'ns').mkdir(parents=True)
        (self.proc_root / 'self' / 'ns' / 'mnt').symlink_to('mnt:[4026531840]')
        (self.proc_root / 'self' / 'root').mkdir()
        (self.proc_root / 'self' / 'mountinfo').write_text(
            '20 1 0:1 / / rw - ext4 /dev/root rw\n', encoding='utf-8',
        )
        self.state = {
            'chroot': False,
            'unit_state': 'inactive',
            'enabled': False,
            'masked': False,
            'stop_rc': 0,
            'stop_leaves_active': False,
            'disable_during_stop': False,
            'start_rc': 0,
            'fail_findmnt': False,
            'next_id': 500,
            'next_loop': 10,
            'loop_back': {},
            'mounts': {},
            'busy_targets': [],
            'calls': [],
        }
        self._save()
        self._install_stubs()

    def enable_erofs_mode(self) -> Path:
        self.layer_dir = self.root / 'layer'
        self.layer_dir.mkdir(parents=True, exist_ok=True)
        self.image.write_bytes(b'erofs-fixture')
        return self.layer_dir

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

    def add_foreign_namespace_mount(self, pid: int, ns_id: str, mountinfo_line: str, root_dir: Path | None = None):
        pdir = self.proc_root / str(pid)
        (pdir / 'ns').mkdir(parents=True, exist_ok=True)
        (pdir / 'ns' / 'mnt').symlink_to(f'mnt:[{ns_id}]')
        if root_dir is not None:
            (pdir / 'root').symlink_to(root_dir)
        else:
            (pdir / 'root').mkdir(exist_ok=True)
        (pdir / 'mountinfo').write_text(mountinfo_line + '\n', encoding='utf-8')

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
s = json.loads(open({str(self.state_file)!r}).read())
if s.get('fail_findmnt'):
    sys.exit(1)
if '-M' in sys.argv:
    target = sys.argv[sys.argv.index('-M') + 1]
    cols = sys.argv[sys.argv.index('-o') + 1] if '-o' in sys.argv else ''
    rows = s['mounts'].get(target, [])
    if not rows:
        sys.exit(1)
    for m in rows:
        src = m.get('source', m['fstype'])
        if 'SOURCE' in cols:
            print(f"{{m['id']}} {{m['parent']}} {{m['fstype']}} {{m['fsroot']}} {{src}} {{m['opts']}}")
        else:
            print(f"{{m['id']}} {{m['parent']}} {{m['fstype']}} {{m['fsroot']}} {{m['opts']}}")
    sys.exit(0)
print('ext4 / rw,relatime')
for target, rows in s['mounts'].items():
    for m in rows:
        print(f"{{m['fstype']}} {{target.replace(' ', '\\\\x20')}} {{m['opts']}}")
sys.exit(0)
""")
        self._write_stub('losetup', f"""#!/usr/bin/env python3
import json, os, sys
s = json.loads(open({str(self.state_file)!r}).read())
col = sys.argv[sys.argv.index('-O') + 1] if '-O' in sys.argv else 'BACK-FILE'
dev = sys.argv[-1]
info = s.get('loop_back', {{}}).get(dev)
if not info:
    sys.exit(1)
if isinstance(info, str):
    back_file, back_ino = info, None
else:
    back_file, back_ino = info.get('file', ''), info.get('ino')
if col == 'BACK-INO':
    if back_ino is None:
        if back_file and os.path.exists(back_file):
            back_ino = os.stat(back_file).st_ino
        else:
            sys.exit(1)
    print(back_ino)
else:
    print(back_file)
sys.exit(0)
""")
        self._write_stub('mount', f"""#!/usr/bin/env python3
import json, os, sys
path = {str(self.state_file)!r}
s = json.loads(open(path).read())
args = sys.argv[1:]
s['calls'].append(['mount'] + args)
target = args[-1]
opts = args[args.index('-o') + 1] if '-o' in args else 'ro'
fstype = args[args.index('-t') + 1] if '-t' in args else 'overlay'
source = 'overlay'
if fstype == 'erofs':
    img = args[-2]
    lnum = s.get('next_loop', 10)
    s['next_loop'] = lnum + 1
    source = f'/dev/loop{{lnum}}'
    ino = os.stat(img).st_ino if os.path.exists(img) else 0
    s.setdefault('loop_back', {{}})[source] = {{'file': img, 'ino': ino}}
rows = s['mounts'].setdefault(target, [])
parents = {{m['parent'] for m in rows}}
top = next((m for m in rows if m['id'] not in parents), None)
new_id = s['next_id']
s['next_id'] = new_id + 1
rows.append({{
    'id': new_id,
    'parent': top['id'] if top else 10,
    'fstype': fstype,
    'fsroot': '/',
    'source': source,
    'opts': opts,
}})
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
open(path, 'w').write(json.dumps(s))
sys.exit(0)
""")
        self._write_stub('systemctl', f"""#!/usr/bin/env python3
import json, os, sys
path = {str(self.state_file)!r}
provider = {str(self.provider)!r}
rootfs = {str(self.rootfs)!r}
config = {str(self.config)!r}
marker = {str(self.managed_marker)!r}
s = json.loads(open(path).read())
quiet = '-q' in sys.argv[1:]
args = [a for a in sys.argv[1:] if a not in ('-q', '--no-reload')]
s['calls'].append(['systemctl'] + sys.argv[1:])
cmd = args[0] if args else ''
rc = 0
def top_of(rows):
    parents = {{m['parent'] for m in rows}}
    return next((m for m in rows if m['id'] not in parents), None)
def is_ours(m):
    if not m or m['fstype'] != 'overlay' or m['fsroot'] != '/':
        return False
    o = ',' + m['opts'] + ','
    if ',lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa,' not in o and f',lowerdir={str(self.root / "layer")}:/usr/share/guestos/fex-mesa,' not in o:
        return False
    return ',upperdir=' not in o and ',workdir=' not in o and ',lowerdir+=' not in o
def marker_matches():
    if not (os.path.isfile(marker) and os.path.isfile(config) and not os.path.islink(config)):
        return False
    st = os.stat(config)
    return open(marker).read().strip() == f'{{st.st_dev}}:{{st.st_ino}}'
if cmd == 'is-active':
    st = s['unit_state']
    if not quiet:
        print(st)
    rc = 0 if st == 'active' else 3
elif cmd == 'is-failed':
    rc = 0 if s['unit_state'] == 'failed' else 1
elif cmd == 'is-enabled':
    if s.get('masked'):
        if not quiet:
            print('masked')
        rc = 1
    elif s.get('enabled'):
        if not quiet:
            print('enabled')
        rc = 0
    else:
        if not quiet:
            print('disabled')
        rc = 1
elif cmd == 'stop':
    rc = s.get('stop_rc', 0)
    for t, r in s.get('mount_on_stop', {{}}).items():
        s['mounts'][t] = r
    if s.get('disable_during_stop'):
        s['enabled'] = False
    if not s.get('stop_leaves_active'):
        s['unit_state'] = 'inactive'
        prows = s['mounts'].get(provider, [])
        ptop = top_of(prows)
        if ptop:
            lpath = {str(self.root / "layer")!r}
            lrows = s['mounts'].get(lpath, [])
            ltop = top_of(lrows)
            erofs_backed = bool(ltop and ltop.get('fstype') == 'erofs')
            has_child = any(t.startswith(provider + '/') or t.startswith(lpath + '/') for t in s['mounts'])
            if not is_ours(ptop) or ((not erofs_backed or has_child) and provider in s.get('busy_targets', [])):
                s['unit_state'] = 'failed'
            else:
                prows.remove(ptop)
                if not prows:
                    s['mounts'].pop(provider, None)
                if erofs_backed and not has_child:
                    lrows.remove(ltop)
                    if not lrows:
                        s['mounts'].pop(lpath, None)
                rrows = s['mounts'].get(rootfs, [])
                rtop = top_of(rrows)
                expected_cfg = json.dumps({{'Config': {{'RootFS': rootfs}}}}, indent=2) + '\\n'
                if os.path.isfile(config) and not os.path.islink(config):
                    if open(config).read() == expected_cfg:
                        if not rrows or is_ours(rtop) or marker_matches():
                            os.unlink(config)
                            if os.path.isfile(marker):
                                os.unlink(marker)
                while rrows:
                    rtop = top_of(rrows)
                    if not is_ours(rtop) or rootfs in s.get('busy_targets', []):
                        break
                    rrows.remove(rtop)
                if not rrows:
                    s['mounts'].pop(rootfs, None)
elif cmd == 'start':
    rc = s.get('start_rc', 0)
    if rc == 0:
        s['unit_state'] = 'active'
        prows = s['mounts'].setdefault(provider, [])
        if not prows:
            nid = s['next_id']
            s['next_id'] = nid + 1
            prows.append({{'id': nid, 'parent': 10, 'fstype': 'overlay', 'fsroot': '/', 'opts': {OUR_OPTS!r}}})
elif cmd == 'reset-failed':
    if s['unit_state'] == 'failed':
        s['unit_state'] = 'inactive'
elif cmd == 'enable':
    s['enabled'] = True
elif cmd == 'disable':
    s['enabled'] = False
    if '--now' in args:
        s['unit_state'] = 'inactive'
elif cmd == 'daemon-reload':
    rc = 0
open(path, 'w').write(json.dumps(s))
sys.exit(rc)
""")

    def _rewrite_ctl(self, script: str) -> str:
        script = script.replace('PROVIDER=/usr/share/guestos/aurora-fex-mesa', f'PROVIDER={shlex.quote(str(self.provider))}')
        script = script.replace('IMAGE=/usr/share/guestos/aurora-fex-mesa-layer.erofs', f'IMAGE={shlex.quote(str(self.image))}')
        if self.layer_dir is not None:
            script = script.replace('LAYER=/usr/share/guestos/aurora-fex-mesa-layer', f'LAYER={shlex.quote(str(self.layer_dir))}')
        script = script.replace('ROOTFS=/run/fex-emu/rootfs', f'ROOTFS={shlex.quote(str(self.rootfs))}')
        script = script.replace('CONFIG=/run/fex-emu/Config.json', f'CONFIG={shlex.quote(str(self.config))}')
        script = script.replace('MANAGED_MARKER=/run/fex-emu/.aurora-managed-config', f'MANAGED_MARKER={shlex.quote(str(self.managed_marker))}')
        script = script.replace('LOCK_FILE=/run/aurora-fex-mesa.lock', f'LOCK_FILE={shlex.quote(str(self.lock_file))}')
        script = script.replace('TX_LOCK=/run/aurora-fex-mesa.tx-lock', f'TX_LOCK={shlex.quote(str(self.tx_lock))}')
        script = script.replace('STATE_UPGRADE=/run/aurora-fex-mesa.upgrade', f'STATE_UPGRADE={shlex.quote(str(self.state_upgrade))}')
        script = script.replace('STATE_ACTIVE=/run/aurora-fex-mesa.upgrade-active', f'STATE_ACTIVE={shlex.quote(str(self.state_active))}')
        script = script.replace('PROC_ROOT=/proc', f'PROC_ROOT={shlex.quote(str(self.proc_root))}')
        script = script.replace('/run/systemd/system', shlex.quote(str(self.systemd_dir)))
        script = script.replace('/usr/lib/systemd/system/aurora-fex-mesa.service', shlex.quote(str(self.unit_file)))
        script = script.replace('/usr/bin/mount', 'mount')
        script = script.replace('/usr/bin/umount', 'umount')
        return script

    def run_ctl(self, subcmd: str):
        script = self._rewrite_ctl(CTL.read_text(encoding='utf-8'))
        helper = self.root / 'aurora-fex-mesa-ctl'
        helper.write_text(script, encoding='utf-8')
        helper.chmod(0o755)
        env = dict(os.environ, PATH=f'{self.bin}:{os.environ["PATH"]}')
        return subprocess.run(['bash', str(helper), subcmd], text=True, capture_output=True, env=env)

    def run_install(self, fn_name: str, hook_present: bool = False):
        script = INSTALL.read_text(encoding='utf-8')
        preamble = (
            f'_T_SYSTEMD={shlex.quote(str(self.systemd_dir))}\n'
            f'_T_PROVIDER={shlex.quote(str(self.provider))}\n'
            f'_T_ROOTFS={shlex.quote(str(self.rootfs))}\n'
            f'_T_CONFIG={shlex.quote(str(self.config))}\n'
            f'_T_MARKER={shlex.quote(str(self.managed_marker))}\n'
            f'_T_TX_LOCK={shlex.quote(str(self.tx_lock))}\n'
            f'_T_UPGRADE={shlex.quote(str(self.state_upgrade))}\n'
            f'_T_ACTIVE={shlex.quote(str(self.state_active))}\n'
            f'_T_PROC={shlex.quote(str(self.proc_root))}\n'
            f'_T_CTL={shlex.quote(str(self.root / "ctl-present" if hook_present else self.root / "ctl-absent"))}\n'
            f'_T_POST_HOOK={shlex.quote(str(self.root / "post-present" if hook_present else self.root / "post-absent"))}\n'
        )
        if hook_present:
            (self.root / 'ctl-present').write_text('#!/bin/bash\n', encoding='utf-8')
            (self.root / 'ctl-present').chmod(0o755)
            (self.root / 'post-present').write_text('', encoding='utf-8')
        script = script.replace('/run/systemd/system', '"$_T_SYSTEMD"')
        script = script.replace('/run/fex-emu/rootfs', '"$_T_ROOTFS"')
        script = script.replace('/run/fex-emu/Config.json', '"$_T_CONFIG"')
        script = script.replace('/run/fex-emu/.aurora-managed-config', '"$_T_MARKER"')
        script = script.replace('/run/aurora-fex-mesa.tx-lock', '"$_T_TX_LOCK"')
        script = script.replace('/run/aurora-fex-mesa.upgrade-active', '"$_T_ACTIVE"')
        script = script.replace('/run/aurora-fex-mesa.upgrade', '"$_T_UPGRADE"')
        script = script.replace('/proc/', '"$_T_PROC"/')
        script = script.replace('/usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl', '"$_T_CTL"')
        script = script.replace('/usr/share/libalpm/hooks/65-aurora-fex-mesa-post.hook', '"$_T_POST_HOOK"')
        script = re.sub(r'/usr/share/guestos/aurora-fex-mesa(?![-\w])', '"$_T_PROVIDER"', script)
        env = dict(os.environ, PATH=f'{self.bin}:{os.environ["PATH"]}')
        return subprocess.run(
            ['bash', '-c', f'{preamble}\n{script}\n{fn_name}\n'],
            text=True, capture_output=True, env=env,
        )


class UpgradeLifecycleTests(unittest.TestCase):
    def _run_pre_upgrade(self, h: UpgradeHarness, mode: str):
        return h.run_ctl('pre-upgrade') if mode == 'ctl' else h.run_install('pre_upgrade')

    def test_hooks_and_service_wire_expected_paths(self):
        self.assertIn('Exec = /usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl pre-upgrade', UPGRADE_HOOK.read_text(encoding='utf-8'))
        self.assertIn('AbortOnFail', UPGRADE_HOOK.read_text(encoding='utf-8'))
        self.assertIn('Operation = Remove', REMOVE_HOOK.read_text(encoding='utf-8'))
        self.assertIn('Exec = /usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl pre-remove', REMOVE_HOOK.read_text(encoding='utf-8'))
        self.assertIn('AbortOnFail', REMOVE_HOOK.read_text(encoding='utf-8'))
        self.assertIn('When = PostTransaction', POST_HOOK.read_text(encoding='utf-8'))
        self.assertIn('Exec = /usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl post-transaction', POST_HOOK.read_text(encoding='utf-8'))
        svc = SERVICE.read_text(encoding='utf-8')
        self.assertIn('ExecStart=/usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl start', svc)
        self.assertIn('ExecStop=/usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl stop', svc)

    def test_start_and_stop_enforce_provider_ownership_and_tx_lock(self):
        with tempfile.TemporaryDirectory(prefix='mesa ctl ') as tmp:
            h = UpgradeHarness(Path(tmp))
            h.enable_erofs_mode()
            foreign = mnt(200, 10, 'ext4', '/', CUSTOM_EXT4_OPTS)
            h.state['mounts'][str(h.provider)] = [foreign]
            h._save()
            self.assertNotEqual(h.run_ctl('start').returncode, 0)
            self.assertNotEqual(h.run_ctl('stop').returncode, 0)
            self.assertEqual(h.load()['mounts'].get(str(h.provider)), [foreign])

            h.state['mounts'].pop(str(h.provider), None)
            h._save()
            h.tx_lock.write_text(f'{os.getpid()} 0\n', encoding='utf-8')
            self.assertNotEqual(h.run_ctl('start').returncode, 0)
            self.assertNotIn(str(h.provider), h.load()['mounts'])

            h.tx_lock.write_text('999999 0\n', encoding='utf-8')
            h.state_upgrade.write_text('enabled 999999 0\n', encoding='utf-8')
            h.state_active.write_text('active-disabled\n', encoding='utf-8')
            r_start = h.run_ctl('start')
            self.assertEqual(r_start.returncode, 0, r_start.stderr)
            self.assertEqual(len(h.load()['mounts'].get(str(h.provider), [])), 1)
            self.assertFalse(h.tx_lock.exists())
            self.assertFalse(h.state_upgrade.exists())
            self.assertFalse(h.state_active.exists())

            r_stop = h.run_ctl('stop')
            self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
            self.assertNotIn(str(h.provider), h.load()['mounts'])

    def test_busy_bind_abort_then_retry_restores_active_but_disabled_service(self):
        for mode in ('ctl', 'install'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix='mesa retry ') as tmp:
                h = UpgradeHarness(Path(tmp))
                h.state['unit_state'] = 'active'
                h.state['enabled'] = False
                h.state['mounts'][str(h.provider)] = [mnt(100, 10)]
                h.state['mounts'][str(h.rootfs)] = [mnt(200, 10)]
                h.state['busy_targets'] = [str(h.rootfs)]
                h._save()
                h.write_managed_config()

                r1 = self._run_pre_upgrade(h, mode)
                self.assertNotEqual(r1.returncode, 0)
                self.assertFalse(h.state_upgrade.exists())
                self.assertFalse(h.tx_lock.exists())
                self.assertEqual(h.state_active.read_text(encoding='utf-8').strip(), 'active-disabled')
                self.assertEqual(h.load()['unit_state'], 'inactive')

                # Still busy -> preserves active-disabled intent.
                r2 = self._run_pre_upgrade(h, mode)
                self.assertNotEqual(r2.returncode, 0)
                self.assertEqual(h.state_active.read_text(encoding='utf-8').strip(), 'active-disabled')

                # Programs exit -> retry succeeds and restores active-but-disabled service.
                h.load()
                h.state['busy_targets'] = []
                h._save()
                r3 = self._run_pre_upgrade(h, mode)
                self.assertEqual(r3.returncode, 0, r3.stderr)
                self.assertTrue(h.tx_lock.exists())
                self.assertTrue(h.state_upgrade.read_text(encoding='utf-8').startswith('active-disabled '))
                self.assertFalse(h.state_active.exists())

                if mode == 'ctl':
                    self.assertEqual(h.run_install('pre_upgrade').returncode, 0)
                    r_post = h.run_ctl('post-transaction')
                else:
                    r_post = h.run_install('post_upgrade')
                self.assertEqual(r_post.returncode, 0, r_post.stderr)
                self.assertEqual(h.load()['unit_state'], 'active')
                self.assertFalse(h.tx_lock.exists())
                self.assertFalse(h.state_upgrade.exists())

    def test_busy_abort_typed_active_marker_handles_clean_retry_and_post_abort_disable(self):
        # Case 1: active-disabled busy abort, then blocking mount is cleared manually before retry ->
        # clean branch MUST consume active-disabled and restore the service!
        with tempfile.TemporaryDirectory(prefix='mesa cleanretry ') as tmp:
            h = UpgradeHarness(Path(tmp))
            h.state['unit_state'] = 'active'
            h.state['enabled'] = False
            h.state['mounts'][str(h.provider)] = [mnt(100, 10)]
            h.state['mounts'][str(h.rootfs)] = [mnt(200, 10)]
            h.state['busy_targets'] = [str(h.rootfs)]
            h._save()
            self.assertNotEqual(h.run_ctl('pre-upgrade').returncode, 0)
            self.assertEqual(h.state_active.read_text(encoding='utf-8').strip(), 'active-disabled')

            # User kills x86 app AND manually unmounts bind before retrying upgrade.
            h.load()
            h.state['mounts'].pop(str(h.rootfs), None)
            h.state['busy_targets'] = []
            h._save()
            r2 = h.run_ctl('pre-upgrade')
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertTrue(h.state_upgrade.read_text(encoding='utf-8').startswith('active-disabled '))
            self.assertFalse(h.state_active.exists())

        # Case 2: enabled service busy abort, then admin explicitly disables service while bind
        # still exists -> retry MUST honor the disable and NOT restart!
        with tempfile.TemporaryDirectory(prefix='mesa disable ') as tmp:
            h = UpgradeHarness(Path(tmp))
            h.state['unit_state'] = 'active'
            h.state['enabled'] = True
            h.state['mounts'][str(h.provider)] = [mnt(100, 10)]
            h.state['mounts'][str(h.rootfs)] = [mnt(200, 10)]
            h.state['busy_targets'] = [str(h.rootfs)]
            h._save()
            self.assertNotEqual(h.run_ctl('pre-upgrade').returncode, 0)
            self.assertEqual(h.state_active.read_text(encoding='utf-8').strip(), 'enabled')

            h.load()
            h.state['enabled'] = False
            h.state['busy_targets'] = []
            h._save()
            r2 = h.run_ctl('pre-upgrade')
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertFalse(h.state_upgrade.exists())
            self.assertFalse(h.state_active.exists())

    def test_cross_namespace_pressure_vessel_and_subpath_mounts_block_upgrade_and_removal(self):
        cases = (
            ('pressure_vessel_ns', {}, (4242, '4026539999',
                '900 1 0:50 / /run/host/usr/share/guestos/aurora-fex-mesa ro - overlay overlay ro,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa'), False),
            ('subpath_lowerdir', {'/mnt/sub': [mnt(300, 10, 'overlay', '/', SUBPATH_LAYER_OVERLAY_OPTS)]}, None, False),
            ('off_path_bind', {'/mnt/other-bind': [mnt(300, 10)]}, None, False),
            ('lowerdir_plus', {'/mnt/plus': [mnt(300, 10, 'overlay', '/', LOWERDIR_PLUS_OPTS)]}, None, False),
            ('mount_under_layer', {'/usr/share/guestos/aurora-fex-mesa-layer/sub': [mnt(300, 10, 'tmpfs', '/', 'rw')]}, None, False),
            ('custom_lower_on_rootfs', {'ROOTFS': [mnt(300, 10, 'overlay', '/', CUSTOM_LAYER_OVERLAY_OPTS)]}, None, False),
            ('subdir_bind_on_rootfs', {'ROOTFS': [mnt(300, 10, 'overlay', '/usr', OUR_OPTS)]}, None, False),
            ('findmnt_unreadable', {}, None, True),
        )
        for label, mounts_spec, ns_spec, fail_findmnt in cases:
            for action in ('pre-upgrade', 'pre-remove'):
                with self.subTest(case=label, action=action), tempfile.TemporaryDirectory(prefix='mesa ref ') as tmp:
                    h = UpgradeHarness(Path(tmp))
                    h.state['fail_findmnt'] = fail_findmnt
                    for k, v in mounts_spec.items():
                        target = str(h.rootfs) if k == 'ROOTFS' else k
                        h.state['mounts'][target] = list(v)
                    if ns_spec is not None:
                        h.add_foreign_namespace_mount(*ns_spec)
                    h._save()

                    r = h.run_ctl(action)
                    self.assertNotEqual(r.returncode, 0, f'{label} ({action}) should have aborted')
                    self.assertFalse(any(c[0] == 'umount' for c in h.load()['calls']))
                    self.assertFalse(h.tx_lock.exists())

    def test_pre_upgrade_aborts_if_tx_lock_cannot_be_written(self):
        with tempfile.TemporaryDirectory(prefix='mesa lockfail ') as tmp:
            h = UpgradeHarness(Path(tmp))
            # Point TX_LOCK to a directory so writing it fails.
            h.tx_lock.mkdir()
            r = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('cannot write', r.stderr)

    def test_abort_diagnostics_are_not_silenced_after_lock_release(self):
        with tempfile.TemporaryDirectory(prefix='mesa stderr ') as tmp:
            h = UpgradeHarness(Path(tmp))
            foreign = mnt(200, 10, 'ext4', '/', CUSTOM_EXT4_OPTS)
            h.state['mounts'][str(h.provider)] = [foreign]
            h._save()
            r = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('non-Aurora mount', r.stderr)

    def test_chrooted_pid_in_same_namespace_does_not_hide_sibling_overlay_mount(self):
        with tempfile.TemporaryDirectory(prefix='mesa chrootns ') as tmp:
            h = UpgradeHarness(Path(tmp))
            shared_root = h.root / 'shared-root'
            shared_root.mkdir()
            # Two sibling PIDs in the SAME mount namespace AND sharing the exact same
            # root dev:inode (e.g. bind-root view): the clean lower PID must never
            # suppress scanning the higher sibling PID's live overlay mount!
            h.add_foreign_namespace_mount(
                1001, '4026539999',
                '20 1 0:1 / / rw - ext4 /dev/root rw',
                root_dir=shared_root,
            )
            h.add_foreign_namespace_mount(
                1002, '4026539999',
                '900 1 0:50 / /run/host/provider ro - overlay overlay ro,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa',
                root_dir=shared_root,
            )
            r = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('still busy', r.stderr)

    def test_failed_upgrade_intent_write_aborts_and_preserves_saved_active_marker(self):
        with tempfile.TemporaryDirectory(prefix='mesa intentfail ') as tmp:
            h = UpgradeHarness(Path(tmp))
            h.state_active.write_text('active-disabled\n', encoding='utf-8')
            # Make STATE_UPGRADE a directory so writing restart intent fails.
            h.state_upgrade.mkdir()
            r = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('failed to persist restart intent', r.stderr)
            self.assertTrue(h.state_active.exists())
            self.assertEqual(h.state_active.read_text(encoding='utf-8').strip(), 'active-disabled')

    def test_missing_proc_self_mountinfo_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix='mesa noproc ') as tmp:
            h = UpgradeHarness(Path(tmp))
            (h.proc_root / 'self/mountinfo').unlink()
            for action in ('pre-upgrade', 'pre-remove'):
                with self.subTest(action=action):
                    r = h.run_ctl(action)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn('cannot read', r.stderr)

    def test_activating_unit_is_stopped_and_restored(self):
        for mode in ('ctl', 'install'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix='mesa act ') as tmp:
                h = UpgradeHarness(Path(tmp))
                h.state['unit_state'] = 'activating'
                h.state['enabled'] = False
                h.state['mounts'][str(h.provider)] = [mnt(100, 10)]
                h._save()

                r = self._run_pre_upgrade(h, mode)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(h.load()['unit_state'], 'inactive')
                self.assertTrue(h.state_upgrade.read_text(encoding='utf-8').startswith('active-disabled '))
                self.assertTrue(h.tx_lock.exists())

    def test_pre_upgrade_checks_provider_ownership_before_stopping_service(self):
        for mode in ('ctl', 'install'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix='mesa foreign ') as tmp:
                h = UpgradeHarness(Path(tmp))
                h.state['unit_state'] = 'active'
                h.state['enabled'] = True
                foreign = mnt(200, 10, 'ext4', '/', CUSTOM_EXT4_OPTS)
                h.state['mounts'][str(h.provider)] = [foreign]
                h._save()

                r = self._run_pre_upgrade(h, mode)
                self.assertNotEqual(r.returncode, 0)
                state = h.load()
                self.assertEqual(state['mounts'].get(str(h.provider)), [foreign])
                self.assertFalse(any('stop' in c for c in state['calls']))

    def test_moved_foreign_mount_on_top_of_aurora_bind_is_never_unmounted_and_blocks(self):
        with tempfile.TemporaryDirectory(prefix='mesa moved ') as tmp:
            h = UpgradeHarness(Path(tmp))
            moved_foreign = mnt(50, 200, 'ext4', '/', CUSTOM_EXT4_OPTS)
            buried_aurora = mnt(200, 10)
            h.state['mounts'][str(h.rootfs)] = [moved_foreign, buried_aurora]
            h._save()

            r = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r.returncode, 0)
            state = h.load()
            self.assertEqual(state['mounts'].get(str(h.rootfs)), [moved_foreign, buried_aurora])
            self.assertFalse(any(c[0] == 'umount' for c in state['calls']))

    def test_foreign_unrelated_mount_and_handwritten_config_both_survive(self):
        for mode in ('ctl', 'install'):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory(prefix='mesa keep ') as tmp:
                h = UpgradeHarness(Path(tmp))
                h.state['unit_state'] = 'active'
                h.state['enabled'] = True
                h.state['mounts'][str(h.provider)] = [mnt(100, 10)]
                foreign = mnt(200, 10, 'ext4', '/', CUSTOM_EXT4_OPTS)
                h.state['mounts'][str(h.rootfs)] = [foreign]
                h._save()
                cfg = h.expected_config()
                h.config.write_text(cfg, encoding='utf-8')

                r = self._run_pre_upgrade(h, mode)
                self.assertEqual(r.returncode, 0, r.stderr)
                state = h.load()
                self.assertEqual(state['mounts'].get(str(h.rootfs)), [foreign])
                self.assertFalse(any(c == ['umount', str(h.rootfs)] for c in state['calls']))
                self.assertEqual(h.config.read_text(encoding='utf-8'), cfg)
                self.assertTrue(h.state_upgrade.exists())

    def test_post_transaction_clears_tx_lock_but_keeps_upgrade_intent_on_start_failure(self):
        with tempfile.TemporaryDirectory(prefix='mesa postfail ') as tmp:
            h = UpgradeHarness(Path(tmp))
            h.state['enabled'] = True
            h.state['start_rc'] = 1
            h._save()
            h.tx_lock.write_text(f'{os.getpid()} 0\n', encoding='utf-8')
            h.state_upgrade.write_text('enabled 1 0\n', encoding='utf-8')
            h.state_active.write_text('enabled\n', encoding='utf-8')

            r = h.run_ctl('post-transaction')
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse(h.tx_lock.exists())
            self.assertFalse(h.state_active.exists())
            self.assertTrue(h.state_upgrade.exists())

    def test_bind_alias_and_parent_bind_overlays_block_upgrade_and_removal(self):
        # Exercises backing (dev, FSROOT) matching for direct bind aliases,
        # subdir binds, parent-directory bind aliases, and btrfs subvol aliases
        # where neither mount target nor overlay lowerdir names canonical $LAYER.
        cases = (
            ('direct_bind_alias', '20 1 0:1 / / rw - ext4 /dev/root rw\n',
             '900 1 0:1 /usr/share/guestos/aurora-fex-mesa-layer /mnt/alias ro - ext4 /dev/root ro'),
            ('bind_alias_with_overlay', '20 1 0:1 / / rw - ext4 /dev/root rw\n',
             '900 1 0:1 /usr/share/guestos/aurora-fex-mesa-layer /mnt/alias ro - ext4 /dev/root ro\n'
             '901 1 0:50 / /mnt/ov ro - overlay overlay ro,lowerdir=/mnt/alias:/srv/x'),
            ('subdir_bind_alias', '20 1 0:1 / / rw - ext4 /dev/root rw\n',
             '900 1 0:1 /usr/share/guestos/aurora-fex-mesa-layer/usr/lib /mnt/lib ro - ext4 /dev/root ro'),
            ('parent_bind_overlay_alias', '20 1 0:1 / / rw - ext4 /dev/root rw\n',
             '900 1 0:1 /usr/share/guestos /mnt/g ro - ext4 /dev/root ro\n'
             '901 1 0:50 / /mnt/ov ro - overlay overlay ro,lowerdir=/mnt/g/aurora-fex-mesa-layer:/srv/x'),
            ('parent_bind_dot_segment_lowerdir', '20 1 0:1 / / rw - ext4 /dev/root rw\n',
             '900 1 0:1 /usr/share/guestos /mnt/g ro - ext4 /dev/root ro\n'
             '901 1 0:50 / /mnt/ov ro - overlay overlay ro,lowerdir=/mnt/g/./aurora-fex-mesa-layer/.:/srv/x'),
            ('hidden_child_mount_ignored_for_backing_dev',
             '20 1 0:1 / / rw - ext4 /dev/root rw\n'
             '40 20 0:99 / /usr/share rw - tmpfs tmpfs rw\n'
             '50 20 0:2 / /usr rw - ext4 /dev/usr rw\n',
             '900 1 0:2 /share/guestos/aurora-fex-mesa-layer /mnt/alias ro - ext4 /dev/usr ro'),
            ('btrfs_subvol_ancestor_bind_overlay', '20 1 0:36 /@ / rw - btrfs /dev/nvme0n1p2 rw,subvol=/@\n',
             '900 1 0:36 /@ /mnt/root ro - btrfs /dev/nvme0n1p2 ro,subvol=/@\n'
             '901 1 0:50 / /mnt/ov ro - overlay overlay ro,lowerdir=/mnt/root/usr/share/guestos/aurora-fex-mesa-layer:/srv/x'),
            ('btrfs_subvol_escaped_space_bind', '20 1 0:36 /@aurora\\040root / rw - btrfs /dev/nvme0n1p2 rw\n',
             '900 1 0:36 /@aurora\\040root/usr/share/guestos/aurora-fex-mesa-layer /mnt/mesa ro - btrfs /dev/nvme0n1p2 ro'),
            ('btrfs_subvol_escaped_space_ancestor_overlay', '20 1 0:36 /@aurora\\040root / rw - btrfs /dev/nvme0n1p2 rw\n',
             '900 1 0:36 /@aurora\\040root /mnt/my\\040root ro - btrfs /dev/nvme0n1p2 ro\n'
             '901 1 0:50 / /mnt/ov ro - overlay overlay ro,lowerdir=/mnt/my\\040root/usr/share/guestos/aurora-fex-mesa-layer:/srv/x'),
            ('relative_lowerdir_fails_closed', '20 1 0:1 / / rw - ext4 /dev/root rw\n',
             '901 1 0:50 / /mnt/ov ro - overlay overlay ro,lowerdir=usr/lib:/srv/base'),
            ('dotdot_lowerdir_fails_closed', '20 1 0:1 / / rw - ext4 /dev/root rw\n',
             '901 1 0:50 / /mnt/ov ro - overlay overlay ro,lowerdir=/usr/share/guestos/../guestos/aurora-fex-mesa-layer:/srv/x'),
        )
        for label, self_mi, proc_mi in cases:
            for mode in ('ctl', 'install'):
                for action in ('pre-upgrade', 'pre-remove'):
                    if mode == 'install' and action == 'pre-remove':
                        continue
                    with self.subTest(case=label, mode=mode, action=action), tempfile.TemporaryDirectory(prefix='mesa alias ') as tmp:
                        h = UpgradeHarness(Path(tmp))
                        (h.proc_root / 'self/mountinfo').write_text(self_mi, encoding='utf-8')
                        h.add_foreign_namespace_mount(5001, '4026539999', proc_mi)
                        r = h.run_ctl(action) if mode == 'ctl' else h.run_install('pre_upgrade')
                        self.assertNotEqual(r.returncode, 0, f'{label} ({mode}/{action}) should have aborted')
                        self.assertFalse(h.tx_lock.exists())

        # Negative control: normal Steam pressure-vessel container bind of /usr at
        # /run/host/usr and standard Docker overlay2 absolute lowerdirs (including
        # names containing "..") with NO reference to $LAYER must NOT block upgrades!
        with tempfile.TemporaryDirectory(prefix='mesa cleanpv ') as tmp:
            h = UpgradeHarness(Path(tmp))
            h.add_foreign_namespace_mount(
                5002, '4026539999',
                '900 1 0:1 /usr /run/host/usr ro - ext4 /dev/root ro\n'
                '901 1 0:63 / /var/lib/docker/overlay2/abc/merged rw - overlay overlay rw,lowerdir=/var/lib/docker/overlay2/l/ABCDEF:/srv/foo..bar,upperdir=/var/lib/docker/overlay2/abc/diff,workdir=/var/lib/docker/overlay2/abc/work',
            )
            r = h.run_ctl('pre-upgrade')
            self.assertEqual(r.returncode, 0, r.stderr)

    def test_unrelated_zombie_allows_tx_while_surviving_thread_or_unreadable_live_task_blocks(self):
        # 1. Plain single-thread zombie (unreadable mountinfo, stat state Z, only self in task/)
        #    must NOT block upgrades or removals.
        for mode in ('ctl', 'install'):
            with self.subTest(case='plain_zombie', mode=mode), tempfile.TemporaryDirectory(prefix='mesa zomb ') as tmp:
                h = UpgradeHarness(Path(tmp))
                zdir = h.proc_root / '777'
                (zdir / 'task' / '777').mkdir(parents=True)
                (zdir / 'stat').write_text('777 (chrome) Z 1 1 1 0 -1 0\n', encoding='utf-8')
                # Unreadable mountinfo (chmod 000 / missing) simulates Linux EINVAL on zombies.
                (zdir / 'task' / '777' / 'stat').write_text('777 (chrome) Z 1 1 1 0 -1 0\n', encoding='utf-8')
                r = h.run_ctl('pre-upgrade') if mode == 'ctl' else h.run_install('pre_upgrade')
                self.assertEqual(r.returncode, 0, r.stderr)

        # 2. Zombie thread-group leader with a SURVIVING worker thread holding an overlay
        #    referencing $LAYER MUST still block!
        for mode in ('ctl', 'install'):
            with self.subTest(case='zombie_leader_live_thread', mode=mode), tempfile.TemporaryDirectory(prefix='mesa zthr ') as tmp:
                h = UpgradeHarness(Path(tmp))
                zdir = h.proc_root / '888'
                (zdir / 'task' / '888').mkdir(parents=True)
                (zdir / 'task' / '889').mkdir(parents=True)
                (zdir / 'stat').write_text('888 (steam) Z 1 1 1 0 -1 0\n', encoding='utf-8')
                (zdir / 'task' / '889' / 'stat').write_text('889 (worker) S 1 1 1 0 -1 0\n', encoding='utf-8')
                (zdir / 'task' / '889' / 'mountinfo').write_text(
                    '900 1 0:50 / /mnt/ov ro - overlay overlay ro,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa\n',
                    encoding='utf-8',
                )
                r = h.run_ctl('pre-upgrade') if mode == 'ctl' else h.run_install('pre_upgrade')
                self.assertNotEqual(r.returncode, 0)

        # 3. Zombie leader with a surviving live thread whose mountinfo is unreadable MUST fail closed!
        with tempfile.TemporaryDirectory(prefix='mesa zthr_unrd ') as tmp:
            h = UpgradeHarness(Path(tmp))
            zdir = h.proc_root / '888'
            (zdir / 'task' / '888').mkdir(parents=True)
            (zdir / 'task' / '889').mkdir(parents=True)
            (zdir / 'stat').write_text('888 (steam) Z 1 1 1 0 -1 0\n', encoding='utf-8')
            (zdir / 'task' / '889' / 'stat').write_text('889 (worker) S 1 1 1 0 -1 0\n', encoding='utf-8')
            r = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('cannot read', r.stderr)

        # 4. Live process (state S) whose mountinfo is unreadable MUST fail closed!
        with tempfile.TemporaryDirectory(prefix='mesa live_unrd ') as tmp:
            h = UpgradeHarness(Path(tmp))
            ldir = h.proc_root / '999'
            ldir.mkdir(parents=True)
            (ldir / 'stat').write_text('999 (app) S 1 1 1 0 -1 0\n', encoding='utf-8')
            r = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('cannot read', r.stderr)

        # 5. Live leader in clean namespace with a LIVE worker thread that unshared
        #    its mount namespace and holds a Mesa overlay MUST block!
        for mode in ('ctl', 'install'):
            with self.subTest(case='live_leader_unshared_worker', mode=mode), tempfile.TemporaryDirectory(prefix='mesa lthr ') as tmp:
                h = UpgradeHarness(Path(tmp))
                ldir = h.proc_root / '910'
                (ldir / 'task' / '910').mkdir(parents=True)
                (ldir / 'task' / '911').mkdir(parents=True)
                (ldir / 'stat').write_text('910 (app) S 1 1 1 0 -1 0\n', encoding='utf-8')
                (ldir / 'mountinfo').write_text('20 1 0:1 / / rw - ext4 /dev/root rw\n', encoding='utf-8')
                (ldir / 'task' / '911' / 'stat').write_text('911 (worker) S 1 1 1 0 -1 0\n', encoding='utf-8')
                (ldir / 'task' / '911' / 'mountinfo').write_text(
                    '900 1 0:50 / /mnt/ov ro - overlay overlay ro,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa\n',
                    encoding='utf-8',
                )
                r = h.run_ctl('pre-upgrade') if mode == 'ctl' else h.run_install('pre_upgrade')
                self.assertNotEqual(r.returncode, 0)

        # 6. Live leader with an unreadable live worker thread MUST fail closed!
        with tempfile.TemporaryDirectory(prefix='mesa lthr_unrd ') as tmp:
            h = UpgradeHarness(Path(tmp))
            ldir = h.proc_root / '920'
            (ldir / 'task' / '920').mkdir(parents=True)
            (ldir / 'task' / '921').mkdir(parents=True)
            (ldir / 'stat').write_text('920 (app) S 1 1 1 0 -1 0\n', encoding='utf-8')
            (ldir / 'mountinfo').write_text('20 1 0:1 / / rw - ext4 /dev/root rw\n', encoding='utf-8')
            (ldir / 'task' / '921' / 'stat').write_text('921 (worker) S 1 1 1 0 -1 0\n', encoding='utf-8')
            r = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('cannot read', r.stderr)

    @unittest.skipUnless(Path('/proc/self/mountinfo').is_file(), 'requires Linux /proc/self/mountinfo')
    def test_real_linux_proc_with_live_zombie_allows_pre_upgrade(self):
        import time

        with tempfile.TemporaryDirectory(prefix='mesa realproc ') as tmp:
            h = UpgradeHarness(Path(tmp))
            # Point PROC_ROOT at real Linux /proc while an unwaited zombie child exists!
            h.proc_root = Path('/proc')
            z = subprocess.Popen(['true'])
            try:
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    st = Path(f'/proc/{z.pid}/stat').read_text(encoding='utf-8')
                    if st.split(') ', 1)[1].startswith('Z '):
                        break
                    time.sleep(0.02)
                r = h.run_ctl('pre-upgrade')
                self.assertEqual(r.returncode, 0, r.stderr)
            finally:
                z.wait()

    def test_post_transaction_rechecks_enablement_for_enabled_intent_but_preserves_active_disabled(self):
        for mode in ('ctl', 'install'):
            # Case 1: enabled intent, admin disabled unit after pre-hook -> MUST NOT start!
            with self.subTest(case='enabled_then_disabled', mode=mode), tempfile.TemporaryDirectory(prefix='mesa postdis ') as tmp:
                h = UpgradeHarness(Path(tmp))
                h.state['enabled'] = False
                h._save()
                h.state_upgrade.write_text('enabled 1 0\n', encoding='utf-8')
                r = h.run_ctl('post-transaction') if mode == 'ctl' else h.run_install('post_upgrade')
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(h.load()['unit_state'], 'inactive')
                self.assertFalse(h.state_upgrade.exists())

            # Case 2: active-disabled intent -> MUST restore even while disabled!
            with self.subTest(case='active_disabled_restored', mode=mode), tempfile.TemporaryDirectory(prefix='mesa postact ') as tmp:
                h = UpgradeHarness(Path(tmp))
                h.state['enabled'] = False
                h._save()
                h.state_upgrade.write_text('active-disabled 1 0\n', encoding='utf-8')
                r = h.run_ctl('post-transaction') if mode == 'ctl' else h.run_install('post_upgrade')
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(h.load()['unit_state'], 'active')
                self.assertFalse(h.state_upgrade.exists())

            # Case 3: active-disabled intent, admin masked unit -> drops marker cleanly without failing!
            with self.subTest(case='active_disabled_masked', mode=mode), tempfile.TemporaryDirectory(prefix='mesa postmsk ') as tmp:
                h = UpgradeHarness(Path(tmp))
                h.state['enabled'] = False
                h.state['masked'] = True
                h._save()
                h.state_upgrade.write_text('active-disabled 1 0\n', encoding='utf-8')
                r = h.run_ctl('post-transaction') if mode == 'ctl' else h.run_install('post_upgrade')
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(h.load()['unit_state'], 'inactive')
                self.assertFalse(h.state_upgrade.exists())

            # Case 4: admin disables an enabled unit DURING systemctl stop -> must NOT be
            # misclassified as active-disabled and must NOT be restarted!
            with self.subTest(case='disabled_during_stop', mode=mode), tempfile.TemporaryDirectory(prefix='mesa disstop ') as tmp:
                h = UpgradeHarness(Path(tmp))
                h.state['unit_state'] = 'active'
                h.state['enabled'] = True
                h.state['disable_during_stop'] = True
                h.state['mounts'][str(h.provider)] = [mnt(100, 10)]
                h._save()
                r = h.run_ctl('pre-upgrade') if mode == 'ctl' else h.run_install('pre_upgrade')
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertFalse(h.state_upgrade.exists())
                self.assertFalse(h.state_active.exists())

    def test_erofs_live_upgrade_succeeds_while_rootfs_provider_and_docker_overlay2_are_busy(self):
        with tempfile.TemporaryDirectory(prefix='mesa erofs_up ') as tmp:
            h = UpgradeHarness(Path(tmp))
            layer = h.enable_erofs_mode()
            erofs_opts = f'ro,nosuid,nodev,relatime,lowerdir={layer}:/usr/share/guestos/fex-mesa,uuid=on'
            h.state['unit_state'] = 'active'
            h.state['enabled'] = True
            h.state['loop_back']['/dev/loop10'] = {'file': str(h.image), 'ino': h.image.stat().st_ino}
            h.state['mounts'][str(layer)] = [mnt(90, 10, 'erofs', '/', 'ro,nosuid,nodev', source='/dev/loop10')]
            h.state['mounts'][str(h.provider)] = [mnt(100, 10, 'overlay', '/', erofs_opts)]
            h.state['mounts'][str(h.rootfs)] = [mnt(101, 10, 'overlay', '/', erofs_opts)]
            h.state['busy_targets'] = [str(h.provider), str(layer), str(h.rootfs)]
            # Docker overlay2 uses relative l/... lowerdirs; must NOT abort an EROFS upgrade.
            h.add_foreign_namespace_mount(
                4242, '4026539999',
                '99 20 0:99 / /var/lib/docker/overlay2/abc/merged rw - overlay overlay rw,lowerdir=l/AAA:l/BBB,upperdir=u,workdir=w',
            )
            h.write_managed_config()
            h._save()

            r_pre = h.run_ctl('pre-upgrade')
            self.assertEqual(r_pre.returncode, 0, r_pre.stderr)
            self.assertIn('is still busy', r_pre.stderr)
            self.assertIn('aurora-fex-mesa.service if it is active', r_pre.stderr)
            self.assertIn('aurora-fex-rootfs (if fex-emu is still installed)', r_pre.stderr)
            st = h.load()
            self.assertEqual(st['unit_state'], 'inactive')
            self.assertNotIn(str(h.provider), st['mounts'])
            self.assertNotIn(str(layer), st['mounts'])
            # Busy EROFS bind at /run/fex-emu/rootfs stays mounted during extraction so running x86 apps keep working.
            self.assertIn(str(h.rootfs), st['mounts'])
            self.assertNotIn(['umount', '-l', str(h.rootfs)], st['calls'])
            self.assertFalse(h.config.exists())
            self.assertTrue(h.tx_lock.exists())
            self.assertTrue(h.state_upgrade.read_text(encoding='utf-8').startswith('enabled '))

            r_post = h.run_ctl('post-transaction')
            self.assertEqual(r_post.returncode, 0, r_post.stderr)
            self.assertEqual(h.load()['unit_state'], 'active')
            self.assertFalse(h.tx_lock.exists())
            self.assertFalse(h.state_upgrade.exists())

    def test_erofs_live_removal_keeps_busy_rootfs_bind_alive_and_cleans_config(self):
        with tempfile.TemporaryDirectory(prefix='mesa erofs_rm ') as tmp:
            h = UpgradeHarness(Path(tmp))
            layer = h.enable_erofs_mode()
            erofs_opts = f'ro,nosuid,nodev,relatime,lowerdir={layer}:/usr/share/guestos/fex-mesa,uuid=on'
            h.state['unit_state'] = 'active'
            h.state['enabled'] = True
            h.state['loop_back']['/dev/loop10'] = {'file': str(h.image), 'ino': h.image.stat().st_ino}
            h.state['mounts'][str(layer)] = [mnt(90, 10, 'erofs', '/', 'ro,nosuid,nodev', source='/dev/loop10')]
            h.state['mounts'][str(h.provider)] = [mnt(100, 10, 'overlay', '/', erofs_opts)]
            h.state['mounts'][str(h.rootfs)] = [mnt(101, 10, 'overlay', '/', erofs_opts)]
            h.state['busy_targets'] = [str(h.provider), str(layer), str(h.rootfs)]
            h.write_managed_config()
            h._save()

            r_rm = h.run_ctl('pre-remove')
            self.assertEqual(r_rm.returncode, 0, r_rm.stderr)
            self.assertIn('is still busy', r_rm.stderr)
            self.assertIn('aurora-fex-rootfs (if fex-emu is still installed)', r_rm.stderr)
            st = h.load()
            self.assertNotIn(str(h.provider), st['mounts'])
            self.assertNotIn(str(layer), st['mounts'])
            # Never umount -l on /run/fex-emu/rootfs: running FEXServer still advertises it until clients exit.
            self.assertIn(str(h.rootfs), st['mounts'])
            self.assertNotIn(['umount', '-l', str(h.rootfs)], st['calls'])
            self.assertFalse(h.config.exists())
            self.assertFalse(h.state_upgrade.exists())

    def test_foreign_mount_on_layer_preserves_perms_and_underneath_foreign_mount_never_exposed(self):
        with tempfile.TemporaryDirectory(prefix='mesa erofs_for ') as tmp:
            h = UpgradeHarness(Path(tmp))
            layer = h.enable_erofs_mode()
            layer.chmod(0o700)
            foreign = mnt(205, 10, 'ext4', '/', CUSTOM_EXT4_OPTS, source='/dev/sda9')
            h.state['mounts'][str(layer)] = [foreign]
            h._save()

            self.assertNotEqual(h.run_ctl('start').returncode, 0)
            # Must NOT chmod 0755 on a mounted foreign filesystem!
            self.assertEqual(stat.S_IMODE(layer.stat().st_mode), 0o700)
            self.assertNotEqual(h.run_ctl('stop').returncode, 0)
            self.assertNotEqual(h.run_ctl('pre-upgrade').returncode, 0)
            self.assertNotEqual(h.run_ctl('pre-remove').returncode, 0)
            self.assertEqual(h.load()['mounts'].get(str(layer)), [foreign])

            # Stale Aurora EROFS layer stacked above a foreign mount must refuse to expose/use the foreign mount.
            h.state['loop_back']['/dev/loop10'] = {'file': f'{h.image} (deleted)', 'ino': 1}
            stale_erofs = mnt(206, 205, 'erofs', '/', 'ro,nosuid,nodev', source='/dev/loop10')
            h.state['mounts'][str(layer)] = [foreign, stale_erofs]
            h._save()
            self.assertNotEqual(h.run_ctl('start').returncode, 0)
            self.assertEqual(h.load()['mounts'].get(str(layer)), [foreign])
            self.assertNotIn(str(h.provider), h.load()['mounts'])

            # Stale Aurora provider stacked above a foreign mount must refuse to cover the foreign mount.
            erofs_opts = f'ro,nosuid,nodev,relatime,lowerdir={layer}:/usr/share/guestos/fex-mesa,uuid=on'
            h.state['mounts'].pop(str(layer), None)
            h.state['mounts'][str(h.provider)] = [
                mnt(300, 10, 'ext4', '/', CUSTOM_EXT4_OPTS, source='/dev/sda8'),
                mnt(301, 300, 'overlay', '/', erofs_opts),
            ]
            h._save()
            self.assertNotEqual(h.run_ctl('start').returncode, 0)
            self.assertEqual([m['id'] for m in h.load()['mounts'].get(str(h.provider), [])], [300])

    def test_child_submount_under_provider_or_layer_blocks_lazy_detach(self):
        with tempfile.TemporaryDirectory(prefix='mesa erofs_sub ') as tmp:
            h = UpgradeHarness(Path(tmp))
            layer = h.enable_erofs_mode()
            erofs_opts = f'ro,nosuid,nodev,relatime,lowerdir={layer}:/usr/share/guestos/fex-mesa,uuid=on'
            h.state['loop_back']['/dev/loop10'] = {'file': str(h.image), 'ino': h.image.stat().st_ino}
            h.state['mounts'][str(layer)] = [mnt(90, 10, 'erofs', '/', 'ro,nosuid,nodev', source='/dev/loop10')]
            h.state['mounts'][str(h.provider)] = [mnt(100, 10, 'overlay', '/', erofs_opts)]
            h.state['mounts'][f'{h.provider}/mnt'] = [mnt(150, 100, 'ext4', '/', CUSTOM_EXT4_OPTS, source='/dev/sdb1')]
            h.state['busy_targets'] = [str(h.provider)]
            h._save()

            r_stop = h.run_ctl('stop')
            self.assertNotEqual(r_stop.returncode, 0)
            self.assertNotIn(['umount', '-l', str(h.provider)], h.load()['calls'])
            self.assertIn(f'{h.provider}/mnt', h.load()['mounts'])

    def test_child_submount_under_rootfs_aborts_upgrade_but_allows_retry_and_removal(self):
        def make_fixture(tmp_dir: str):
            h = UpgradeHarness(Path(tmp_dir))
            layer = h.enable_erofs_mode()
            erofs_opts = f'ro,nosuid,nodev,relatime,lowerdir={layer}:/usr/share/guestos/fex-mesa,uuid=on'
            child = f'{h.rootfs}/usr/lib32'
            h.state['unit_state'] = 'active'
            h.state['enabled'] = True
            h.state['loop_back']['/dev/loop10'] = {'file': str(h.image), 'ino': h.image.stat().st_ino}
            h.state['mounts'][str(layer)] = [mnt(90, 10, 'erofs', '/', 'ro,nosuid,nodev', source='/dev/loop10')]
            h.state['mounts'][str(h.provider)] = [mnt(100, 10, 'overlay', '/', erofs_opts)]
            h.state['mounts'][str(h.rootfs)] = [mnt(101, 10, 'overlay', '/', erofs_opts)]
            h.state['mounts'][child] = [mnt(151, 101, 'ext4', '/', CUSTOM_EXT4_OPTS, source='/dev/sdb2')]
            h.state['busy_targets'] = [str(h.provider), str(layer), str(h.rootfs)]
            h.write_managed_config()
            h._save()
            return h, layer, child

        with tempfile.TemporaryDirectory(prefix='mesa rootfs_sub ') as tmp:
            h, layer, child = make_fixture(tmp)

            # Upgrade must abort BEFORE stopping the service so post-transaction
            # rebind cannot overmount and hide the child mount beneath $ROOTFS.
            r_pre = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r_pre.returncode, 0)
            self.assertIn('child mounts', r_pre.stderr)
            st = h.load()
            self.assertEqual(st['unit_state'], 'active')
            self.assertIn(str(h.provider), st['mounts'])
            self.assertIn(str(layer), st['mounts'])
            self.assertIn(str(h.rootfs), st['mounts'])
            self.assertIn(child, st['mounts'])
            self.assertFalse(h.tx_lock.exists())
            self.assertFalse(h.state_upgrade.exists())

            # Unmount the child mount while keeping a busy reader on $ROOTFS:
            # retry must now succeed and post-transaction restores the service.
            st['mounts'].pop(child, None)
            h.state = st
            h._save()
            r_retry = h.run_ctl('pre-upgrade')
            self.assertEqual(r_retry.returncode, 0, r_retry.stderr)
            st2 = h.load()
            self.assertEqual(st2['unit_state'], 'inactive')
            self.assertIn(str(h.rootfs), st2['mounts'])
            r_post = h.run_ctl('post-transaction')
            self.assertEqual(r_post.returncode, 0, r_post.stderr)
            self.assertEqual(h.load()['unit_state'], 'active')

        # Removal does not overmount $ROOTFS, so a child mount under $ROOTFS
        # must NOT block pre-remove (and remains untouched on busy $ROOTFS).
        with tempfile.TemporaryDirectory(prefix='mesa rootfs_sub_rm ') as tmp:
            h, _layer, child = make_fixture(tmp)

            r_rm = h.run_ctl('pre-remove')
            self.assertEqual(r_rm.returncode, 0, r_rm.stderr)
            self.assertIn('is still busy', r_rm.stderr)
            self.assertIn('aurora-fex-rootfs (if fex-emu is still installed)', r_rm.stderr)
            st = h.load()
            self.assertIn(str(h.rootfs), st['mounts'])
            self.assertIn(child, st['mounts'])
            self.assertFalse(h.config.exists())

    def test_erofs_idle_upgrade_and_removal_unmount_rootfs_quietly(self):
        for action in ('pre-upgrade', 'pre-remove'):
            for unit_state in ('active', 'inactive'):
                with self.subTest(action=action, unit_state=unit_state), tempfile.TemporaryDirectory(prefix='mesa erofs_idle ') as tmp:
                    h = UpgradeHarness(Path(tmp))
                    layer = h.enable_erofs_mode()
                    erofs_opts = f'ro,nosuid,nodev,relatime,lowerdir={layer}:/usr/share/guestos/fex-mesa,uuid=on'
                    h.state['unit_state'] = unit_state
                    h.state['enabled'] = True
                    h.state['loop_back']['/dev/loop10'] = {'file': str(h.image), 'ino': h.image.stat().st_ino}
                    if unit_state == 'active':
                        h.state['mounts'][str(layer)] = [mnt(90, 10, 'erofs', '/', 'ro,nosuid,nodev', source='/dev/loop10')]
                        h.state['mounts'][str(h.provider)] = [mnt(100, 10, 'overlay', '/', erofs_opts)]
                    h.state['mounts'][str(h.rootfs)] = [mnt(101, 10, 'overlay', '/', erofs_opts)]
                    h.write_managed_config()
                    h._save()

                    r = h.run_ctl(action)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(r.stderr, '')
                    st = h.load()
                    self.assertNotIn(str(h.rootfs), st['mounts'])
                    self.assertNotIn(str(h.provider), st['mounts'])
                    self.assertNotIn(str(layer), st['mounts'])
                    self.assertFalse(h.config.exists())

        # Inactive service with a lingering busy $ROOTFS bind during pre-upgrade also warns
        # and directs the user to aurora-fex-rootfs (without starting the stopped service)
        # while still cleaning any stale managed Config.json.
        with tempfile.TemporaryDirectory(prefix='mesa erofs_inact_busy ') as tmp:
            h = UpgradeHarness(Path(tmp))
            layer = h.enable_erofs_mode()
            erofs_opts = f'ro,nosuid,nodev,relatime,lowerdir={layer}:/usr/share/guestos/fex-mesa,uuid=on'
            h.state['unit_state'] = 'inactive'
            h.state['enabled'] = True
            h.state['mounts'][str(h.rootfs)] = [mnt(101, 10, 'overlay', '/', erofs_opts)]
            h.state['busy_targets'] = [str(h.rootfs)]
            h.write_managed_config()
            h._save()

            r = h.run_ctl('pre-upgrade')
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn('is still busy', r.stderr)
            self.assertIn('aurora-fex-mesa.service if it is active', r.stderr)
            self.assertIn('/usr/lib/fex-emu/aurora-fex-rootfs (if fex-emu is still installed)', r.stderr)
            self.assertIn(str(h.rootfs), h.load()['mounts'])
            self.assertFalse(h.config.exists())

    def test_child_submount_under_provider_or_layer_aborts_tx_and_keeps_layer_when_provider_busy(self):
        # Pre-stop guard covers $PROVIDER and $LAYER for both upgrade and removal.
        for action in ('pre-upgrade', 'pre-remove'):
            for parent_kind in ('provider', 'layer'):
                with self.subTest(action=action, parent_kind=parent_kind), tempfile.TemporaryDirectory(prefix='mesa sub_early ') as tmp:
                    h = UpgradeHarness(Path(tmp))
                    layer = h.enable_erofs_mode()
                    erofs_opts = f'ro,nosuid,nodev,relatime,lowerdir={layer}:/usr/share/guestos/fex-mesa,uuid=on'
                    h.state['unit_state'] = 'active'
                    h.state['enabled'] = True
                    h.state['loop_back']['/dev/loop10'] = {'file': str(h.image), 'ino': h.image.stat().st_ino}
                    h.state['mounts'][str(layer)] = [mnt(90, 10, 'erofs', '/', 'ro,nosuid,nodev', source='/dev/loop10')]
                    h.state['mounts'][str(h.provider)] = [mnt(100, 10, 'overlay', '/', erofs_opts)]
                    child = f'{h.provider}/mnt' if parent_kind == 'provider' else f'{layer}/mnt'
                    parent_id = 100 if parent_kind == 'provider' else 90
                    h.state['mounts'][child] = [mnt(150, parent_id, 'ext4', '/', CUSTOM_EXT4_OPTS, source='/dev/sdb1')]
                    h._save()

                    r = h.run_ctl(action)
                    self.assertNotEqual(r.returncode, 0)
                    self.assertIn('child mounts', r.stderr)
                    st = h.load()
                    self.assertEqual(st['unit_state'], 'active')
                    self.assertIn(str(h.provider), st['mounts'])
                    self.assertIn(str(layer), st['mounts'])
                    self.assertIn(child, st['mounts'])
                    self.assertFalse(h.tx_lock.exists())

        # If a child mount appears under $PROVIDER during systemctl stop so
        # detach_our_provider fails, stop_provider_for_tx must NOT detach $LAYER
        # out from under the still-mounted $PROVIDER.
        with tempfile.TemporaryDirectory(prefix='mesa sub_race ') as tmp:
            h = UpgradeHarness(Path(tmp))
            layer = h.enable_erofs_mode()
            erofs_opts = f'ro,nosuid,nodev,relatime,lowerdir={layer}:/usr/share/guestos/fex-mesa,uuid=on'
            child = f'{h.provider}/mnt'
            h.state['unit_state'] = 'active'
            h.state['enabled'] = True
            h.state['loop_back']['/dev/loop10'] = {'file': str(h.image), 'ino': h.image.stat().st_ino}
            h.state['mounts'][str(layer)] = [mnt(90, 10, 'erofs', '/', 'ro,nosuid,nodev', source='/dev/loop10')]
            h.state['mounts'][str(h.provider)] = [mnt(100, 10, 'overlay', '/', erofs_opts)]
            h.state['busy_targets'] = [str(h.provider)]
            h.state['mount_on_stop'] = {child: [mnt(150, 100, 'ext4', '/', CUSTOM_EXT4_OPTS, source='/dev/sdb1')]}
            h._save()

            r = h.run_ctl('pre-upgrade')
            self.assertNotEqual(r.returncode, 0)
            st = h.load()
            self.assertIn(str(h.provider), st['mounts'])
            self.assertIn(str(layer), st['mounts'])
            self.assertIn(child, st['mounts'])
            self.assertNotIn(['umount', str(layer)], st['calls'])
            self.assertNotIn(['umount', '-l', str(layer)], st['calls'])

        # layer_mount_is_current must fail closed when BACK-INO cannot be read,
        # so `start` replaces the layer mount instead of assuming it is current.
        with tempfile.TemporaryDirectory(prefix='mesa bad_ino ') as tmp:
            h = UpgradeHarness(Path(tmp))
            layer = h.enable_erofs_mode()
            h.state['loop_back']['/dev/loop10'] = {'file': str(h.image), 'ino': ''}
            h.state['mounts'][str(layer)] = [mnt(90, 10, 'erofs', '/', 'ro,nosuid,nodev', source='/dev/loop10')]
            h._save()

            r = h.run_ctl('start')
            self.assertEqual(r.returncode, 0, r.stderr)
            st = h.load()
            self.assertIn(['umount', str(layer)], st['calls'])
            self.assertEqual(st['mounts'][str(layer)][-1]['source'], '/dev/loop10')
            self.assertEqual(st['loop_back']['/dev/loop10']['ino'], h.image.stat().st_ino)


def _build_minimal_chroot(root: Path):
    """Populate a tiny chroot with bash/coreutils/awk/grep/flock + stubbed mount/systemctl."""
    for d in ('dev', 'proc/self', 'usr/bin', 'usr/lib', 'var/lib/pacman', 'etc', 'tmp',
              'run/systemd/system', 'run/fex-emu',
              'usr/share/libalpm/hooks', 'usr/share/guestos/aurora-fex-mesa',
              'usr/share/guestos/aurora-fex-mesa-layer', 'usr/share/guestos/fex-mesa'):
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / 'proc/self/mountinfo').write_text('20 1 0:1 / / rw - ext4 /dev/root rw\n', encoding='utf-8')
    dev_null = root / 'dev/null'
    try:
        os.mknod(dev_null, stat.S_IFCHR | 0o666, os.makedev(1, 3))
        os.chmod(dev_null, 0o666)
    except OSError:
        dev_null.write_bytes(b'')
        dev_null.chmod(0o666)
    (root / 'bin').symlink_to('usr/bin')
    (root / 'lib').symlink_to('usr/lib')
    if Path('/lib64').exists():
        (root / 'lib64').symlink_to('usr/lib')
        (root / 'usr/lib64').symlink_to('lib')
    bins = (
        'bash', 'sh', 'awk', 'grep', 'cat', 'rm', 'touch', 'mkdir', 'chmod',
        'mv', 'mktemp', 'od', 'tr', 'ls', 'stat', 'tail', 'true', 'false',
        'flock', 'readlink', 'dirname',
    )
    copied_libs = set()
    for name in bins:
        src = shutil.which(name)
        if not src:
            continue
        dst = root / 'usr/bin' / name
        shutil.copy2(src, dst)
        out = subprocess.run(['ldd', src], text=True, capture_output=True)
        for m in re.findall(r'(/\S+\.so[^\s]*)', out.stdout):
            if m in copied_libs or not os.path.exists(m):
                continue
            copied_libs.add(m)
            shutil.copy2(m, root / 'usr/lib' / os.path.basename(m))

    def write_stub(name: str, content: str):
        p = root / 'usr/bin' / name
        p.write_text(content, encoding='utf-8')
        p.chmod(0o755)

    write_stub('systemd-detect-virt', '#!/bin/bash\nexit 1\n')
    write_stub('mountpoint', r'''#!/bin/bash
target="${!#}"
[[ -f /tmp/mounts.txt ]] && grep -Fq " $target " /tmp/mounts.txt
''')
    write_stub('findmnt', r'''#!/bin/bash
[[ -f /tmp/fail_findmnt ]] && exit 1
if [[ " $* " == *" -M "* ]]; then
  target="${!#}"
  [[ -f /tmp/mounts.txt ]] || exit 1
  if [[ "$*" == *"SOURCE"* ]]; then
    awk -v t="$target" '$2 == t { src=(NF>=7?$7:$4); print $1, $3, $4, $5, src, $6; found=1 } END { exit !found }' /tmp/mounts.txt
  elif [[ " $* " == *" ID,PARENT,"* ]]; then
    awk -v t="$target" '$2 == t { print $1, $3, $4, $5, $6; found=1 } END { exit !found }' /tmp/mounts.txt
  else
    awk -v t="$target" '$2 == t { print $4, $6; found=1 } END { exit !found }' /tmp/mounts.txt
  fi
else
  echo "ext4 / rw,relatime"
  if [[ -f /tmp/mounts.txt ]]; then
    awk '{ print $4, $2, $6 }' /tmp/mounts.txt
  fi
fi
''')
    write_stub('losetup', r'''#!/bin/bash
dev="${!#}"
[[ -f /tmp/loops.txt ]] || exit 1
if [[ " $* " == *" BACK-INO "* ]]; then
  awk -v d="$dev" '$1 == d { print $3; found=1 } END { exit !found }' /tmp/loops.txt
else
  awk -v d="$dev" '$1 == d { print $2; found=1 } END { exit !found }' /tmp/loops.txt
fi
''')
    write_stub('mount', r'''#!/bin/bash
echo "mount $*" >> /tmp/calls.log
target="${!#}"
if [[ " $* " == *" -t erofs "* ]]; then
  img="${@: -2:1}"
  ino=$(stat -c '%i' "$img" 2>/dev/null || echo 1)
  echo "/dev/loop10 $img $ino" > /tmp/loops.txt
  echo "499 $target 10 erofs / ro,nosuid,nodev /dev/loop10" >> /tmp/mounts.txt
elif [[ " $* " == *" --bind "* ]]; then
  opts=$(awk '$2 == "/usr/share/guestos/aurora-fex-mesa" { o=$6 } END { print (o ? o : "ro,nosuid,nodev,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa") }' /tmp/mounts.txt 2>/dev/null)
  echo "501 $target 10 overlay / $opts" >> /tmp/mounts.txt
elif [[ " $* " == *" -t overlay "* ]]; then
  opts=$(printf '%s\n' "$@" | awk 'prev=="-o"{print; exit} {prev=$0}')
  echo "500 $target 10 overlay / ${opts:-ro,nosuid,nodev,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa}" >> /tmp/mounts.txt
fi
exit 0
''')
    write_stub('umount', r'''#!/bin/bash
echo "umount $*" >> /tmp/calls.log
lazy=0
[[ " $* " == *" -l "* ]] && lazy=1
target="${!#}"
if (( ! lazy )) && [[ -f /tmp/busy.txt ]] && grep -Fxq "$target" /tmp/busy.txt; then
  exit 1
fi
[[ -f /tmp/mounts.txt ]] || exit 1
awk -v t="$target" '
  $2 == t { rows[++n]=$0; ids[n]=$1; parents[$3]=1; next }
  { other[++m]=$0 }
  END {
    top = 0
    for (i=1; i<=n; i++) if (!(ids[i] in parents)) { top=i; break }
    if (!top) exit 1
    for (i=1; i<=m; i++) print other[i]
    for (i=1; i<=n; i++) if (i != top) print rows[i]
  }
' /tmp/mounts.txt > /tmp/mounts.next || exit 1
mv /tmp/mounts.next /tmp/mounts.txt
''')
    write_stub('systemctl', r'''#!/bin/bash
commit=$(cat /usr/share/guestos/aurora-fex-mesa-layer/.aurora-mesa-commit 2>/dev/null || echo none)
echo "systemctl $* commit=$commit" >> /tmp/calls.log
quiet=0
args=()
for a in "$@"; do
  [[ $a == -q || $a == --no-reload ]] && { [[ $a == -q ]] && quiet=1; continue; }
  args+=("$a")
done
cmd="${args[0]:-}"
state=$(cat /tmp/unit_state 2>/dev/null || echo inactive)
enabled=$(cat /tmp/unit_enabled 2>/dev/null || echo 0)
case "$cmd" in
  is-active)
    (( quiet )) || echo "$state"
    [[ $state == active ]] && exit 0 || exit 3 ;;
  is-failed)
    [[ $state == failed ]] && exit 0 || exit 1 ;;
  is-enabled)
    if [[ $enabled == 1 ]]; then
      (( quiet )) || echo enabled
      exit 0
    else
      (( quiet )) || echo disabled
      exit 1
    fi ;;
  stop)
    echo inactive > /tmp/unit_state
    if [[ -x /usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl ]]; then
      if ! /usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl stop; then
        echo failed > /tmp/unit_state
      fi
    elif mountpoint -q /usr/share/guestos/aurora-fex-mesa; then
      if ! umount /usr/share/guestos/aurora-fex-mesa; then
        echo failed > /tmp/unit_state
      fi
    fi
    if [[ -x /usr/lib/fex-emu/aurora-fex-rootfs ]]; then
      /usr/lib/fex-emu/aurora-fex-rootfs || :
    fi
    exit 0 ;;
  start)
    if [[ -x /usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl ]]; then
      /usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl start || exit 1
    else
      mount -t overlay overlay /usr/share/guestos/aurora-fex-mesa || exit 1
    fi
    echo active > /tmp/unit_state
    exit 0 ;;
  reset-failed)
    [[ $state == failed ]] && echo inactive > /tmp/unit_state
    exit 0 ;;
  enable)
    echo 1 > /tmp/unit_enabled
    exit 0 ;;
  disable)
    echo 0 > /tmp/unit_enabled
    for a in "${args[@]}"; do [[ $a == --now ]] && echo inactive > /tmp/unit_state; done
    exit 0 ;;
  daemon-reload|show)
    exit 0 ;;
esac
exit 0
''')


def _make_pkg(
    out_dir: Path,
    name: str,
    version: str,
    files: dict[str, tuple[str, int]],
    install_script: str | None = None,
    conflicts: list[str] | None = None,
) -> Path:
    stage = out_dir / f'stage-{name}-{version}'
    stage.mkdir(parents=True)
    pkginfo = (
        f'pkgname = {name}\n'
        f'pkgbase = {name}\n'
        f'pkgver = {version}\n'
        f'pkgdesc = test fixture\n'
        f'url = https://example.invalid\n'
        f'builddate = 1700000000\n'
        f'packager = test\n'
        f'size = 1024\n'
        f'arch = any\n'
    )
    for conflict in conflicts or []:
        pkginfo += f'conflict = {conflict}\n'
    (stage / '.PKGINFO').write_text(pkginfo, encoding='utf-8')
    members = ['.PKGINFO']
    if install_script is not None:
        (stage / '.INSTALL').write_text(install_script, encoding='utf-8')
        members.append('.INSTALL')
    for rel, (content, mode) in files.items():
        p = stage / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding='utf-8')
        p.chmod(mode)
        members.append(rel)
    pkg = out_dir / f'{name}-{version}-any.pkg.tar'
    subprocess.run(['bsdtar', '-cf', str(pkg), '-C', str(stage), *members], check=True)
    return pkg


@unittest.skipUnless(
    os.geteuid() == 0 and shutil.which('pacman') and shutil.which('bsdtar') and shutil.which('flock'),
    'real pacman transaction tests require root and Arch pacman/bsdtar/flock',
)
class RealPacmanTransactionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='pacman-tx-')
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.root = self.base / 'root'
        self.pkgs = self.base / 'pkgs'
        self.pkgs.mkdir()
        _build_minimal_chroot(self.root)
        self.conf = self.base / 'pacman.conf'
        self.conf.write_text(
            '[options]\nArchitecture = auto\nSigLevel = Never\n',
            encoding='utf-8',
        )

    def _pacman(self, *args):
        return subprocess.run(
            ['pacman', '--noconfirm', '--config', str(self.conf),
             '--root', str(self.root), '--dbpath', str(self.root / 'var/lib/pacman'),
             '--hookdir', str(self.root / 'usr/share/libalpm/hooks'), *args],
            text=True, capture_output=True,
        )

    def _mesa_pkg_v3(self, version: str) -> Path:
        return _make_pkg(
            self.pkgs, 'mesa-aurora-fex-guest', version,
            {
                'usr/share/guestos/aurora-fex-mesa-layer/.aurora-mesa-commit': (version + '\n', 0o644),
                'usr/lib/systemd/system/aurora-fex-mesa.service': (SERVICE.read_text(encoding='utf-8'), 0o644),
                'usr/share/libalpm/hooks/60-aurora-fex-mesa-upgrade.hook': (UPGRADE_HOOK.read_text(encoding='utf-8'), 0o644),
                'usr/share/libalpm/hooks/60-aurora-fex-mesa-remove.hook': (REMOVE_HOOK.read_text(encoding='utf-8'), 0o644),
                'usr/share/libalpm/hooks/65-aurora-fex-mesa-post.hook': (POST_HOOK.read_text(encoding='utf-8'), 0o644),
                'usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl': (CTL.read_text(encoding='utf-8'), 0o755),
            },
            install_script=INSTALL.read_text(encoding='utf-8'),
            conflicts=['fex-emu<2611.1.r20261128.d0165c3130-3'],
        )

    def _fex_pkg(self, version: str) -> Path:
        return _make_pkg(
            self.pkgs, 'fex-emu', version,
            {
                'usr/lib/fex-emu/aurora-fex-rootfs': ((FEX_DIR / 'aurora-fex-rootfs').read_text(encoding='utf-8'), 0o755),
                'usr/lib/fex-emu/aurora-fex-provider-up': ((FEX_DIR / 'aurora-fex-provider-up').read_text(encoding='utf-8'), 0o755),
                'usr/share/libalpm/hooks/70-aurora-fex-provider.hook': ((FEX_DIR / '70-aurora-fex-provider.hook').read_text(encoding='utf-8'), 0o644),
                'usr/share/libalpm/hooks/71-aurora-fex-rootfs.hook': ((FEX_DIR / '71-aurora-fex-rootfs.hook').read_text(encoding='utf-8'), 0o644),
            },
            install_script=(FEX_DIR / 'fex-emu.install').read_text(encoding='utf-8'),
        )

    def test_busy_removal_is_aborted_by_pre_remove_hook(self):
        pkg3 = self._mesa_pkg_v3('1:1.0-3')
        r_inst = self._pacman('-U', str(pkg3))
        self.assertEqual(r_inst.returncode, 0, r_inst.stderr)

        (self.root / 'tmp/mounts.txt').write_text(
            '600 /mnt/live-bind 10 overlay / ro,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa\n',
            encoding='utf-8',
        )
        r_rm = self._pacman('-R', 'mesa-aurora-fex-guest')
        self.assertNotEqual(r_rm.returncode, 0)
        self.assertTrue((self.root / 'usr/share/guestos/aurora-fex-mesa-layer/.aurora-mesa-commit').exists())

        (self.root / 'tmp/mounts.txt').write_text('', encoding='utf-8')
        r_rm2 = self._pacman('-R', 'mesa-aurora-fex-guest')
        self.assertEqual(r_rm2.returncode, 0, r_rm2.stderr)
        self.assertFalse((self.root / 'usr/share/guestos/aurora-fex-mesa-layer/.aurora-mesa-commit').exists())
        self.assertFalse((self.root / 'run/aurora-fex-mesa.tx-lock').exists())

    def test_combined_fex_and_mesa_upgrade_never_starts_provider_before_mesa_extracts(self):
        pkg3 = self._mesa_pkg_v3('1:1.0-3')
        fex3 = self._fex_pkg('2611.1.r20261128.d0165c3130-3')
        self.assertEqual(self._pacman('-U', str(pkg3), str(fex3)).returncode, 0)

        (self.root / 'tmp/unit_enabled').write_text('1\n', encoding='utf-8')
        (self.root / 'tmp/unit_state').write_text('inactive\n', encoding='utf-8')
        (self.root / 'tmp/mounts.txt').write_text('', encoding='utf-8')
        (self.root / 'tmp/calls.log').write_text('', encoding='utf-8')

        pkg4 = self._mesa_pkg_v3('1:1.0-4')
        fex4 = self._fex_pkg('2611.1.r20261128.d0165c3130-4')
        r_up = self._pacman('-U', str(fex4), str(pkg4))
        self.assertEqual(r_up.returncode, 0, r_up.stderr)
        calls = (self.root / 'tmp/calls.log').read_text(encoding='utf-8').splitlines()
        start_calls = [c for c in calls if c.startswith('systemctl start aurora-fex-mesa.service')]
        # Must NEVER start while 1:1.0-3 is still on disk (during fex-emu post_upgrade);
        # only starts once 1:1.0-4 has extracted and PostTransaction released .tx-lock!
        self.assertEqual(start_calls, ['systemctl start aurora-fex-mesa.service commit=1:1.0-4'], calls)
        self.assertFalse((self.root / 'run/aurora-fex-mesa.tx-lock').exists())

    def test_pacman_blocks_mixed_fex_v2_with_mesa_v3_and_allows_lockstep_upgrade(self):
        fex2 = _make_pkg(self.pkgs, 'fex-emu', '2611.1.r20261128.d0165c3130-2', {})
        mesa2 = _make_pkg(
            self.pkgs, 'mesa-aurora-fex-guest', '1:1.0-2',
            {'usr/share/guestos/aurora-fex-mesa-layer/.aurora-mesa-commit': ('1:1.0-2\n', 0o644)},
        )
        self.assertEqual(self._pacman('-U', str(fex2), str(mesa2)).returncode, 0)

        mesa3 = self._mesa_pkg_v3('1:1.0-3')
        r_mixed = self._pacman('-U', str(mesa3))
        self.assertNotEqual(r_mixed.returncode, 0, 'pacman must reject mesa -3 alongside unhardened fex-emu -2')
        self.assertIn('conflict', (r_mixed.stdout + r_mixed.stderr).lower())

        fex3 = self._fex_pkg('2611.1.r20261128.d0165c3130-3')
        r_both = self._pacman('-U', str(fex3), str(mesa3))
        self.assertEqual(r_both.returncode, 0, r_both.stderr)

    def test_first_install_of_mesa_v3_with_fex_v2_to_v3_never_invokes_fex_v2_helper(self):
        # Simulate pre-hardening fex-emu -2 whose aurora-fex-rootfs unconditionally
        # clobbers custom /run/fex-emu/Config.json if ExecStartPost runs before fex-emu -3 extracts.
        fex2 = _make_pkg(
            self.pkgs, 'fex-emu', '2611.1.r20261128.d0165c3130-2',
            {
                'usr/lib/fex-emu/aurora-fex-rootfs': (
                    '#!/bin/sh\necho v2-clobber > /tmp/v2-helper-called\necho clobbered > /run/fex-emu/Config.json\n',
                    0o755,
                ),
            },
        )
        self.assertEqual(self._pacman('-U', str(fex2)).returncode, 0)
        custom_cfg = '{"Config":{"RootFS":"/srv/custom","TSOEnabled":"1"}}\n'
        (self.root / 'run/fex-emu/Config.json').write_text(custom_cfg, encoding='utf-8')
        # Add ExecStartPost simulation on systemctl start in this chroot so invoking
        # start before fex-emu -3 extracts would execute fex-emu -2's helper!
        ctl_stub = self.root / 'usr/bin/systemctl'
        ctl_stub.write_text(
            ctl_stub.read_text(encoding='utf-8').replace(
                '    echo active > /tmp/unit_state\n',
                '    echo active > /tmp/unit_state\n    if [[ -x /usr/lib/fex-emu/aurora-fex-rootfs ]]; then /usr/lib/fex-emu/aurora-fex-rootfs || :; fi\n',
            ),
            encoding='utf-8',
        )

        # Install mesa -3 FIRST in argument order alongside fex-emu -3 upgrade.
        mesa3 = self._mesa_pkg_v3('1:1.0-3')
        fex3 = self._fex_pkg('2611.1.r20261128.d0165c3130-3')
        r_tx = self._pacman('-U', str(mesa3), str(fex3))
        self.assertEqual(r_tx.returncode, 0, r_tx.stderr)
        self.assertFalse((self.root / 'tmp/v2-helper-called').exists(), 'mesa post_install must never invoke fex-emu -2 helper')
        self.assertEqual((self.root / 'run/fex-emu/Config.json').read_text(encoding='utf-8'), custom_cfg)
        self.assertEqual((self.root / 'tmp/unit_state').read_text(encoding='utf-8').strip(), 'active')

    def test_abort_after_mesa_hook_leaves_no_live_lock_and_respects_subsequent_disable(self):
        pkg3 = self._mesa_pkg_v3('1:1.0-3')
        self.assertEqual(self._pacman('-U', str(pkg3)).returncode, 0)
        (self.root / 'tmp/unit_enabled').write_text('1\n', encoding='utf-8')
        (self.root / 'tmp/unit_state').write_text('active\n', encoding='utf-8')
        (self.root / 'tmp/mounts.txt').write_text(
            '500 /usr/share/guestos/aurora-fex-mesa 10 overlay / ro,nosuid,nodev,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa\n',
            encoding='utf-8',
        )
        abort_hook = self.root / 'usr/share/libalpm/hooks/61-fail.hook'
        abort_hook.write_text(
            '[Trigger]\nOperation = Upgrade\nType = Package\nTarget = mesa-aurora-fex-guest\n'
            '[Action]\nWhen = PreTransaction\nAbortOnFail\nExec = /usr/bin/false\n',
            encoding='utf-8',
        )
        pkg4 = self._mesa_pkg_v3('1:1.0-4')
        r_abort = self._pacman('-U', str(pkg4))
        self.assertNotEqual(r_abort.returncode, 0)
        self.assertEqual((self.root / 'tmp/unit_state').read_text(encoding='utf-8').strip(), 'inactive')
        self.assertTrue((self.root / 'run/aurora-fex-mesa.upgrade').exists())

        abort_hook.unlink()
        (self.root / 'tmp/unit_enabled').write_text('0\n', encoding='utf-8')
        r_retry = self._pacman('-U', str(pkg4))
        self.assertEqual(r_retry.returncode, 0, r_retry.stderr)
        self.assertEqual((self.root / 'tmp/unit_state').read_text(encoding='utf-8').strip(), 'inactive')
        self.assertFalse((self.root / 'run/aurora-fex-mesa.upgrade').exists())
        self.assertFalse((self.root / 'run/aurora-fex-mesa.tx-lock').exists())

    def test_first_v2_to_v3_upgrade_with_real_v2_hook_restores_service_and_installs_v3_guards(self):
        pkg2 = _make_pkg(
            self.pkgs, 'mesa-aurora-fex-guest', '1:1.0-2',
            {
                'usr/share/guestos/aurora-fex-mesa-layer/.aurora-mesa-commit': ('1:1.0-2\n', 0o644),
                'usr/lib/systemd/system/aurora-fex-mesa.service': ('[Unit]\n', 0o644),
                'usr/share/libalpm/hooks/60-aurora-fex-mesa-upgrade.hook': (LEGACY_V2_HOOK, 0o644),
            },
        )
        self.assertEqual(self._pacman('-U', str(pkg2)).returncode, 0)
        (self.root / 'tmp/unit_enabled').write_text('1\n', encoding='utf-8')
        (self.root / 'tmp/unit_state').write_text('active\n', encoding='utf-8')
        (self.root / 'tmp/mounts.txt').write_text(
            '500 /usr/share/guestos/aurora-fex-mesa 10 overlay / ro,nosuid,nodev,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa\n',
            encoding='utf-8',
        )

        pkg3 = self._mesa_pkg_v3('1:1.0-3')
        r_up = self._pacman('-U', str(pkg3))
        self.assertEqual(r_up.returncode, 0, r_up.stderr)
        self.assertEqual((self.root / 'tmp/unit_state').read_text(encoding='utf-8').strip(), 'active')
        self.assertFalse((self.root / 'run/aurora-fex-mesa.upgrade').exists())
        self.assertFalse((self.root / 'run/aurora-fex-mesa.tx-lock').exists())
        # Verify -3's new removal guard is now active immediately after the -2 -> -3 transition.
        (self.root / 'tmp/mounts.txt').write_text(
            '600 /mnt/other-bind 10 overlay / ro,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer/usr:/srv/x\n',
            encoding='utf-8',
        )
        r_rm = self._pacman('-R', 'mesa-aurora-fex-guest')
        self.assertNotEqual(r_rm.returncode, 0)
        self.assertTrue((self.root / 'usr/share/guestos/aurora-fex-mesa-layer/.aurora-mesa-commit').exists())

    def _mesa_pkg_erofs(self, version: str) -> Path:
        return _make_pkg(
            self.pkgs, 'mesa-aurora-fex-guest', version,
            {
                'usr/share/guestos/aurora-fex-mesa-layer.erofs': (f'erofs-{version}\n', 0o644),
                'usr/lib/systemd/system/aurora-fex-mesa.service': (SERVICE.read_text(encoding='utf-8'), 0o644),
                'usr/share/libalpm/hooks/60-aurora-fex-mesa-upgrade.hook': (UPGRADE_HOOK.read_text(encoding='utf-8'), 0o644),
                'usr/share/libalpm/hooks/60-aurora-fex-mesa-remove.hook': (REMOVE_HOOK.read_text(encoding='utf-8'), 0o644),
                'usr/share/libalpm/hooks/65-aurora-fex-mesa-post.hook': (POST_HOOK.read_text(encoding='utf-8'), 0o644),
                'usr/lib/mesa-aurora-fex-guest/aurora-fex-mesa-ctl': (CTL.read_text(encoding='utf-8'), 0o755),
            },
            install_script=INSTALL.read_text(encoding='utf-8'),
            conflicts=['fex-emu<2611.1.r20261207.f6abfc287b-2'],
        )

    def test_erofs_live_upgrade_and_removal_succeed_with_busy_x86_programs(self):
        pkg1 = self._mesa_pkg_erofs('1:2.0-1')
        fex2 = self._fex_pkg('2611.1.r20261207.f6abfc287b-2')
        r_inst = self._pacman('-U', str(pkg1), str(fex2))
        self.assertEqual(r_inst.returncode, 0, r_inst.stderr)

        img = self.root / 'usr/share/guestos/aurora-fex-mesa-layer.erofs'
        ino1 = img.stat().st_ino
        (self.root / 'tmp/unit_enabled').write_text('1\n', encoding='utf-8')
        (self.root / 'tmp/unit_state').write_text('active\n', encoding='utf-8')
        (self.root / 'tmp/loops.txt').write_text(f'/dev/loop10 /usr/share/guestos/aurora-fex-mesa-layer.erofs {ino1}\n', encoding='utf-8')
        (self.root / 'tmp/mounts.txt').write_text(
            '499 /usr/share/guestos/aurora-fex-mesa-layer 10 erofs / ro,nosuid,nodev /dev/loop10\n'
            '500 /usr/share/guestos/aurora-fex-mesa 10 overlay / ro,nosuid,nodev,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa\n'
            '501 /run/fex-emu/rootfs 10 overlay / ro,nosuid,nodev,lowerdir=/usr/share/guestos/aurora-fex-mesa-layer:/usr/share/guestos/fex-mesa\n',
            encoding='utf-8',
        )
        (self.root / 'tmp/busy.txt').write_text(
            '/usr/share/guestos/aurora-fex-mesa\n/usr/share/guestos/aurora-fex-mesa-layer\n/run/fex-emu/rootfs\n',
            encoding='utf-8',
        )

        # Upgrade while all three mounts are busy (e.g., Perimeter81 + Steam running).
        pkg2 = self._mesa_pkg_erofs('1:2.0-2')
        r_up = self._pacman('-U', str(pkg2))
        self.assertEqual(r_up.returncode, 0, r_up.stderr)
        self.assertEqual(img.read_text(encoding='utf-8'), 'erofs-1:2.0-2\n')
        self.assertEqual((self.root / 'tmp/unit_state').read_text(encoding='utf-8').strip(), 'active')
        self.assertFalse((self.root / 'run/aurora-fex-mesa.tx-lock').exists())
        self.assertFalse((self.root / 'run/aurora-fex-mesa.upgrade').exists())

        # Removal while all three mounts are busy also succeeds cleanly, leaving busy /run/fex-emu/rootfs intact.
        r_rm = self._pacman('-R', 'mesa-aurora-fex-guest')
        self.assertEqual(r_rm.returncode, 0, r_rm.stderr)
        self.assertFalse(img.exists())
        self.assertIn('/run/fex-emu/rootfs', (self.root / 'tmp/mounts.txt').read_text(encoding='utf-8'))
        self.assertFalse((self.root / 'run/aurora-fex-mesa.tx-lock').exists())


if __name__ == '__main__':
    unittest.main()
