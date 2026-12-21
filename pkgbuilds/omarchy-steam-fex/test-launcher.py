#!/usr/bin/env python3
"""Offline launcher tests: fake Steam/userpages/muvm/FEX, real Bash and Python, temporary HOME."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


LAUNCHER = Path(os.environ.get(
    'STEAM_LAUNCHER_TEST_SCRIPT',
    Path(__file__).with_name('omarchy-launch-steam'),
))
LAUNCH_SHELL = Path(os.environ.get(
    'STEAM_LAUNCH_SHELL_TEST_SCRIPT',
    Path(__file__).with_name('omarchy-steam-launch-shell'),
))

# A representative minified Steam network initialization block, including
# surrounding code that must survive the patch. Deliberately not a regex.
ORIGINAL = (
    'before();const t=(0,Ab.cd)("System.Network.RegisterForDeviceChanges");'
    't&&SteamClient.System.Network.RegisterForDeviceChanges(this.OnNetworkDevicesChanged),'
    '(0,Ab.cd)("System.Network.GetProxyInfo")&&SteamClient.System.Network.GetProxyInfo().then(e=>this.m_proxyInfo=e),'
    '(0,Ab.cd)("System.Network.RegisterForConnectivityTestChanges")&&SteamClient.System.Network.RegisterForConnectivityTestChanges(this.OnConnectivityTestStateChanged),'
    't||(this.m_bIsAwaitingInitialNetworkState=!1);after();'
)

MOCK = '''
import json, os
from pathlib import Path
import shutil, sys
name = Path(sys.argv[0]).name
if name == 'uname':
    print(os.environ.get('TEST_ARCH', 'aarch64'))
    sys.exit(0)
if name == 'getconf':
    print(os.environ.get('TEST_PAGESIZE', '16384'))
    sys.exit(0)
if name == 'userpages':
    if sys.argv[1:3] == ['4k', 'true']:
        sys.exit(int(os.environ.get('TEST_USERPAGES_RC', '1')))
    with open(os.environ['TEST_CALLS'], 'a') as log:
        log.write(json.dumps({
            'argv': [name, *sys.argv[1:]],
            'graphics_provider': os.environ.get('STEAM_COMPAT_GRAPHICS_PROVIDER'),
            'launch_shell': os.environ.get('STEAM_GAME_LAUNCH_SHELL'),
        }) + '\\n')
    assert sys.argv[1] == '4k'
    target = shutil.which(sys.argv[2])
    assert target is not None, f'missing mocked binary: {sys.argv[2]}'
    os.execv(target, sys.argv[2:])
if name == 'steam-4k-pages':
    if sys.argv[1:] == ['true']:
        sys.exit(int(os.environ.get('TEST_STEAM_4K_HELPER_RC', '1')))
    sys.exit(2)
with open(os.environ['TEST_CALLS'], 'a') as log:
    log.write(json.dumps({
        'argv': [name, *sys.argv[1:]],
        'graphics_provider': os.environ.get('STEAM_COMPAT_GRAPHICS_PROVIDER'),
        'launch_shell': os.environ.get('STEAM_GAME_LAUNCH_SHELL'),
    }) + '\\n')
if name == 'muvm':
    assert sys.argv[1:3] == ['--', 'FEXBash']
    os.execv(shutil.which('FEXBash'), sys.argv[2:])
if name == 'FEXBash':
    os.execv('/bin/bash', ['/bin/bash', *sys.argv[1:]])
sys.exit(int(os.environ.get('TEST_EXIT', '0')))
'''


class SteamLauncherTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='steam-fex-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.user_home = self.root / 'home with spaces'
        self.user_home.mkdir()
        self.tools = self.root / 'tools'
        self.tools.mkdir()
        self.calls_path = self.root / 'calls.jsonl'
        self.provider = self.root / 'graphics_provider.json'
        self.provider.write_text('{"graphics_provider_v0": {}}\n')
        self.aurora_tool = self.root / 'fex-aurora'
        self.aurora_tool.mkdir()
        (self.aurora_tool / 'FEXCompatTool').write_text('#!/bin/sh\n')
        (self.aurora_tool / 'FEXCompatTool').chmod(0o755)
        (self.aurora_tool / 'fex-compat-tool').symlink_to('FEXCompatTool')
        (self.aurora_tool / 'emulator.json').write_text('{"emulator_v0": {}}\n')
        self.steam_4k_helper = self.root / 'steam-4k-pages'
        self.mock(self.steam_4k_helper)
        self.env = {
            k: v for k, v in os.environ.items()
            if k not in (
                'STEAM_COMPAT_GRAPHICS_PROVIDER',
                'AURORA_FEX_GRAPHICS_PROVIDER',
                'AURORA_FEX_STEAM_TOOL',
                'AURORA_USERPAGES_LAUNCHER',
                'OMARCHY_STEAM_FORCE_MUVM',
                'OMARCHY_STEAM_4K_HELPER',
                'OMARCHY_STEAM_LAUNCH_SHELL',
                'OMARCHY_STEAM_USE_VALVE_FEX',
                'STEAM_GAME_LAUNCH_SHELL',
            )
        }
        self.env.update(
            HOME=str(self.user_home),
            PATH=str(self.tools),
            TEST_CALLS=str(self.calls_path),
            TEST_ARCH='aarch64',
            TEST_PAGESIZE='16384',
            TEST_USERPAGES_RC='1',
            TEST_STEAM_4K_HELPER_RC='1',
            TEST_EXIT='0',
            AURORA_FEX_GRAPHICS_PROVIDER=str(self.provider),
            AURORA_FEX_STEAM_TOOL=str(self.aurora_tool),
            OMARCHY_STEAM_4K_HELPER=str(self.steam_4k_helper),
            OMARCHY_STEAM_LAUNCH_SHELL=str(LAUNCH_SHELL),
        )
        for name in ['mkdir', 'cat', 'python3', 'readlink']:
            (self.tools / name).symlink_to(shutil.which(name))
        for name in ['uname', 'getconf', 'userpages', 'muvm', 'FEXBash', 'steam']:
            self.mock(self.tools / name)
        self.fex_launcher = self.user_home / '.local/share/fex-steam/steam-launcher/bin_steam.sh'
        self.mock(self.fex_launcher)
        self.steam_root = self.user_home / '.local/share/Steam'
        self.ui = self.steam_root / 'steamui'
        self.desktop = self.user_home / '.local/share/applications/steam.desktop'

    def mock(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'#!{sys.executable}\n' + MOCK)
        path.chmod(0o755)

    def run_launcher_result(self, *args, expected=0):
        result = subprocess.run(['/bin/bash', str(LAUNCHER), *args], env=self.env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expected, result.stderr)
        records = [json.loads(line) for line in self.calls_path.read_text().splitlines()] if self.calls_path.exists() else []
        return records, result.stderr

    def run_launcher(self, *args, expected=0):
        records, _ = self.run_launcher_result(*args, expected=expected)
        return [record['argv'] for record in records]

    def chunk(self, content=ORIGINAL, name='chunk~network.js'):
        self.ui.mkdir(parents=True, exist_ok=True)
        path = self.ui / name
        path.write_text(content)
        return path

    def client_ready(self):
        self.ui.mkdir(parents=True, exist_ok=True)
        binary = self.steam_root / 'ubuntu12_64/steamui.so'
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.touch()

    def assert_desktop(self):
        text = self.desktop.read_text()
        self.assertIn('\nExec=omarchy-launch-steam %U\n', text)
        self.assertIn('x-scheme-handler/steam;x-scheme-handler/steamlink;', text)

    def assert_fex(self, calls, flags, user_args):
        args = [str(self.fex_launcher), *flags, *user_args]
        self.assertEqual(calls, [
            ['muvm', '--', 'FEXBash', '-c', 'exec "$@"', 'omarchy-steam', *args],
            ['FEXBash', '-c', 'exec "$@"', 'omarchy-steam', *args],
            ['bin_steam.sh', *flags, *user_args],
        ])

    # --- user4k-native path tests ---

    def test_user4k_via_userpages_prefers_native_steam_over_stale_fex_steam_and_muvm(self):
        self.env['TEST_USERPAGES_RC'] = '0'
        args = ['steam://rungameid/42', 'arg with spaces', '$(touch nope)', '']
        records, stderr = self.run_launcher_result(*args)
        self.assertEqual([r['argv'] for r in records], [
            ['userpages', '4k', 'steam', *args],
            ['steam', *args],
        ])
        self.assertEqual(records[-1]['graphics_provider'], str(self.provider))
        self.assertEqual(records[-1]['launch_shell'], str(LAUNCH_SHELL))
        self.assertEqual(stderr, '')
        self.assertFalse(self.desktop.exists())

    def test_launch_shell_opt_out_and_caller_override(self):
        self.env['TEST_USERPAGES_RC'] = '0'
        self.env['OMARCHY_STEAM_USE_VALVE_FEX'] = '1'
        records, _ = self.run_launcher_result()
        self.assertIsNone(records[-1]['launch_shell'])

        self.calls_path.unlink()
        del self.env['OMARCHY_STEAM_USE_VALVE_FEX']
        self.env['STEAM_GAME_LAUNCH_SHELL'] = '/custom/launch-shell'
        records, _ = self.run_launcher_result()
        self.assertEqual(records[-1]['launch_shell'], '/custom/launch-shell')

    def test_dangling_link_with_trailing_newline_does_not_enable_launch_shell(self):
        self.env['TEST_USERPAGES_RC'] = '0'
        link = self.aurora_tool / 'fex-compat-tool'
        link.unlink()
        link.symlink_to('FEXCompatTool\n')
        records, _ = self.run_launcher_result()
        self.assertIsNone(records[-1]['launch_shell'])

    def test_launch_shell_rejects_legacy_wrapper_and_wrong_symlink_target(self):
        self.env['TEST_USERPAGES_RC'] = '0'
        (self.aurora_tool / 'fex-compat-tool').unlink()
        (self.aurora_tool / 'fex-compat-tool').write_text('#!/bin/sh\n')
        (self.aurora_tool / 'fex-compat-tool').chmod(0o755)
        records, _ = self.run_launcher_result()
        self.assertIsNone(records[-1]['launch_shell'])

        self.calls_path.unlink()
        (self.aurora_tool / 'other-bin').write_text('#!/bin/sh\n')
        (self.aurora_tool / 'other-bin').chmod(0o755)
        (self.aurora_tool / 'fex-compat-tool').unlink()
        (self.aurora_tool / 'fex-compat-tool').symlink_to('other-bin')
        records, _ = self.run_launcher_result()
        self.assertIsNone(records[-1]['launch_shell'])

    def test_already_4k_pages_launches_native_steam_directly_without_rewrapping(self):
        self.env['TEST_PAGESIZE'] = '4096'
        self.env['TEST_USERPAGES_RC'] = '0'
        records, stderr = self.run_launcher_result('steam://open/main')
        self.assertEqual([r['argv'] for r in records], [['steam', 'steam://open/main']])
        self.assertEqual(records[0]['graphics_provider'], str(self.provider))
        self.assertEqual(stderr, '')

    def test_steam_4k_helper_prefers_native_steam_when_userpages_absent(self):
        (self.tools / 'userpages').unlink()
        self.env['AURORA_USERPAGES_LAUNCHER'] = ''
        self.env['TEST_STEAM_4K_HELPER_RC'] = '0'
        records, stderr = self.run_launcher_result('steam://open/main')
        self.assertEqual([r['argv'] for r in records], [['steam', 'steam://open/main']])
        self.assertEqual(records[0]['graphics_provider'], str(self.provider))
        self.assertEqual(stderr, '')

    def test_caller_graphics_provider_override_is_preserved(self):
        self.env['TEST_USERPAGES_RC'] = '0'
        self.env['STEAM_COMPAT_GRAPHICS_PROVIDER'] = '/custom/provider.json'
        records, _ = self.run_launcher_result()
        self.assertEqual(records[-1]['graphics_provider'], '/custom/provider.json')

    def test_missing_graphics_provider_leaves_env_unset(self):
        self.env['TEST_USERPAGES_RC'] = '0'
        self.provider.unlink()
        records, _ = self.run_launcher_result()
        self.assertIsNone(records[-1]['graphics_provider'])

    def test_force_muvm_zero_still_prefers_native_user4k_steam(self):
        self.env['TEST_USERPAGES_RC'] = '0'
        self.env['OMARCHY_STEAM_FORCE_MUVM'] = '0'
        records, stderr = self.run_launcher_result('steam://open/main')
        self.assertEqual([r['argv'] for r in records], [
            ['userpages', '4k', 'steam', 'steam://open/main'],
            ['steam', 'steam://open/main'],
        ])
        self.assertEqual(stderr, '')

    def test_force_muvm_override_selects_legacy_path_even_when_user4k_active(self):
        self.env['TEST_USERPAGES_RC'] = '0'
        self.env['OMARCHY_STEAM_FORCE_MUVM'] = '1'
        records, stderr = self.run_launcher_result('steam://open/main')
        self.assert_fex([r['argv'] for r in records], ['-cef-force-occlusion'], ['steam://open/main'])
        self.assertIn('legacy muvm path is deprecated', stderr)
        self.assertEqual(records[-1]['graphics_provider'], str(self.provider))

    def test_user4k_exit_status_is_preserved(self):
        self.env['TEST_USERPAGES_RC'] = '0'
        self.env['TEST_EXIT'] = '37'
        records, _ = self.run_launcher_result('arg', expected=37)
        self.assertEqual([r['argv'] for r in records], [
            ['userpages', '4k', 'steam', 'arg'],
            ['steam', 'arg'],
        ])

    # --- --prepare and legacy muvm fallback tests ---

    def test_prepare_without_client_only_writes_user_desktop(self):
        self.assertEqual(self.run_launcher('--prepare'), [])
        self.assert_desktop()
        self.assertFalse(self.steam_root.exists())

    def test_prepare_patches_matching_chunks_and_preserves_original(self):
        for identifier in ['Ab.cd', '_A2.x9']:
            with self.subTest(identifier=identifier):
                original = ORIGINAL.replace('Ab.cd', identifier)
                path = self.chunk(original, f'chunk~{identifier}.js')
                self.assertEqual(self.run_launcher('--prepare'), [])
                patched = path.read_text()
                self.assertTrue(patched.startswith('before();'))
                self.assertTrue(patched.endswith(';after();'))
                self.assertIn(f'const t=(0,{identifier})("System.Network.RegisterForDeviceChanges")&&!!', patched)
                self.assertEqual(patched.count('catch(e){}'), 3)
                self.assertIn('this.m_bIsAwaitingInitialNetworkState=!1,this.m_bIsConnectedToANetwork=!0', patched)
                self.assertEqual(path.with_suffix('.js.omarchy-bak').read_text(), original)
        self.assert_desktop()

    def test_repeated_prepare_is_idempotent_and_keeps_first_backup(self):
        path = self.chunk()
        self.run_launcher('--prepare')
        patched, modified = path.read_bytes(), path.stat().st_mtime_ns
        self.run_launcher('--prepare')
        self.assertEqual(path.read_bytes(), patched)
        self.assertEqual(path.stat().st_mtime_ns, modified)
        path.write_text(ORIGINAL.replace('Ab.cd', 'New.api'))
        self.run_launcher('--prepare')
        self.assertIn('(0,New.api)', path.read_text())
        self.assertEqual(path.with_suffix('.js.omarchy-bak').read_text(), ORIGINAL)

    def test_unmatched_code_and_other_filenames_are_untouched(self):
        for name, content in [('chunk~changed.js', 'otherNetworkCode();'), ('other.js', ORIGINAL)]:
            path = self.chunk(content, name)
            self.run_launcher('--prepare')
            self.assertEqual(path.read_text(), content)
            self.assertFalse(path.with_suffix('.js.omarchy-bak').exists())

    def test_unrelated_connected_state_does_not_skip_original_block(self):
        original = 'other.m_bIsConnectedToANetwork=!0;' + ORIGINAL
        path = self.chunk(original)
        self.run_launcher('--prepare')
        self.assertIn('catch(e){}', path.read_text())
        self.assertTrue(path.read_text().startswith('other.m_bIsConnectedToANetwork=!0;'))
        self.assertEqual(path.with_suffix('.js.omarchy-bak').read_text(), original)
        patched, modified = path.read_bytes(), path.stat().st_mtime_ns
        self.run_launcher('--prepare')
        self.assertEqual(path.read_bytes(), patched)
        self.assertEqual(path.stat().st_mtime_ns, modified)

    def test_existing_desktop_override_is_preserved_during_prepare_and_launch(self):
        self.client_ready()
        self.chunk()
        self.desktop.parent.mkdir(parents=True)
        customized = '[Desktop Entry]\nName=My Steam\nExec=my-steam-wrapper %U\nX-User-Setting=keep\n'
        self.desktop.write_text(customized)
        modified = self.desktop.stat().st_mtime_ns
        for args in [('--prepare',), ()]:
            self.run_launcher(*args)
            self.assertEqual(self.desktop.read_text(), customized)
            self.assertEqual(self.desktop.stat().st_mtime_ns, modified)

    def test_existing_desktop_symlink_is_preserved_even_with_missing_target(self):
        self.desktop.parent.mkdir(parents=True)
        target = self.user_home / 'custom-steam.desktop'
        self.desktop.symlink_to(target)
        self.run_launcher('--prepare')
        self.assertTrue(self.desktop.is_symlink())
        self.assertFalse(target.exists())

    def test_repeated_prepare_does_not_rewrite_created_desktop_override(self):
        self.run_launcher('--prepare')
        original, modified = self.desktop.read_bytes(), self.desktop.stat().st_mtime_ns
        self.run_launcher('--prepare')
        self.assertEqual(self.desktop.read_bytes(), original)
        self.assertEqual(self.desktop.stat().st_mtime_ns, modified)

    def test_only_first_matching_block_is_patched(self):
        path = self.chunk(ORIGINAL + ORIGINAL)
        self.run_launcher('--prepare')
        self.assertEqual(path.read_text().count('m_bIsConnectedToANetwork=!0'), 1)
        self.assertIn(ORIGINAL, path.read_text())

    def test_initial_legacy_launch_keeps_bootstrap_enabled_and_preserves_arguments(self):
        args = ['steam://rungameid/123', 'argument with spaces', '$(touch unwanted)', '']
        records, stderr = self.run_launcher_result(*args)
        self.assert_fex([r['argv'] for r in records], ['-cef-force-occlusion'], args)
        self.assertIn('legacy muvm path is deprecated', stderr)
        self.assert_desktop()
        self.assertFalse(self.steam_root.exists())

    def test_ui_directory_alone_does_not_disable_bootstrap(self):
        path = self.chunk()
        self.assert_fex(self.run_launcher(), ['-cef-force-occlusion'], [])
        self.assertEqual(path.read_text(), ORIGINAL)

    def test_ready_legacy_launch_patches_and_keeps_update_checks_enabled(self):
        path = self.chunk()
        self.client_ready()
        args = ['steam://open/main']
        self.assert_fex(self.run_launcher(*args), ['-cef-force-occlusion', '-noverifyfiles'], args)
        self.assertIn('m_bIsConnectedToANetwork=!0', path.read_text())
        self.assert_desktop()

    def test_missing_fex_components_fall_back_without_modifying_user_files(self):
        for missing in [self.tools / 'muvm', self.tools / 'FEXBash', self.fex_launcher]:
            with self.subTest(missing=missing.name):
                missing.unlink()
                self.env['TEST_EXIT'] = '23'
                records, stderr = self.run_launcher_result('arg with spaces', expected=23)
                self.assertEqual([r['argv'] for r in records], [['steam', 'arg with spaces']])
                self.assertEqual(records[0]['graphics_provider'], str(self.provider))
                self.assertIn('4 KiB user pages are unavailable', stderr)
                self.assertFalse(self.desktop.exists())
                self.calls_path.unlink()
                self.mock(missing)

    def test_x86_prepare_is_noop_and_launch_falls_back(self):
        self.env['TEST_ARCH'] = 'x86_64'
        path = self.chunk()
        self.assertEqual(self.run_launcher('--prepare'), [])
        self.assertFalse(self.desktop.exists())
        self.assertEqual(path.read_text(), ORIGINAL)
        records, _ = self.run_launcher_result('steam://open/main')
        self.assertEqual([r['argv'] for r in records], [['steam', 'steam://open/main']])
        self.assertIsNone(records[0]['graphics_provider'])

    def test_fex_exit_status_is_preserved(self):
        self.env['TEST_EXIT'] = '29'
        self.assert_fex(self.run_launcher(expected=29), ['-cef-force-occlusion'], [])


class SteamLaunchShellTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='steam-launch-shell-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.steam_dir = self.root / 'Steam Library'
        self.valve_fex = self.steam_dir / 'steamapps/common/FEX-Emu'
        self.valve_fex.mkdir(parents=True)
        self.aurora_fex = self.root / 'aurora-fex'
        self.aurora_fex.mkdir()
        self.slr = self.steam_dir / 'steamapps/common/SteamLinuxRuntime_soldier'
        self.slr.mkdir(parents=True)
        self.scout = self.steam_dir / 'steamapps/common/SteamLinuxRuntime'
        self.scout.mkdir(parents=True)
        self.compat_data = self.steam_dir / 'steamapps/compatdata/250900'
        self.compat_data.mkdir(parents=True)
        self.wrapper_dir = self.steam_dir / 'linuxarm64'
        self.wrapper_dir.mkdir(parents=True)
        self.reaper_dir = self.steam_dir / 'steamrtarm64'
        self.reaper_dir.mkdir(parents=True)
        self.out = self.root / 'invoked.json'

        pass_stub = f"""#!{sys.executable}
import os, sys
idx = sys.argv.index('--')
os.execv(sys.argv[idx + 1], sys.argv[idx + 1:])
"""
        for p in [self.wrapper_dir / 'steam-launch-wrapper', self.reaper_dir / 'reaper']:
            p.write_text(pass_stub)
            p.chmod(0o755)

        tool_stub = f"""#!{sys.executable}
import json, os, sys
with open({str(self.out)!r}, 'w') as fh:
    json.dump({{
        'exe': sys.argv[0],
        'argv': sys.argv[1:],
        'tool_paths': os.environ.get('STEAM_COMPAT_TOOL_PATHS'),
        'mounts': os.environ.get('STEAM_COMPAT_MOUNTS'),
        'launch_shell': os.environ.get('STEAM_GAME_LAUNCH_SHELL'),
        'foo': os.environ.get('FOO'),
    }}, fh)
sys.exit(int(os.environ.get('TEST_TOOL_EXIT', '0')))
"""
        for tool_dir, name in [(self.valve_fex, 'fex-compat-tool'), (self.aurora_fex, 'FEXCompatTool')]:
            p = tool_dir / name
            p.write_text(tool_stub)
            p.chmod(0o755)
        (self.aurora_fex / 'fex-compat-tool').symlink_to('FEXCompatTool')
        (self.aurora_fex / 'emulator.json').write_text('{"emulator_v0": {}}\n')

        self.env = {
            'PATH': '/usr/bin:/bin',
            'AURORA_FEX_STEAM_TOOL': str(self.aurora_fex),
            'STEAM_COMPAT_DATA_PATH': str(self.compat_data),
            'STEAM_GAME_LAUNCH_SHELL': str(LAUNCH_SHELL),
        }

    def run_shell(self, command, extra_env=None, expected=0):
        env = dict(self.env)
        if extra_env:
            for k, v in extra_env.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        result = subprocess.run(['/bin/bash', str(LAUNCH_SHELL), command], env=env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expected, result.stderr)
        return json.loads(self.out.read_text())

    def real_steam_chain(self, verb='waitforexitandrun', tail=None):
        if tail is None:
            tail = f"'{self.scout}'/scout-on-soldier-entry-point-v2 -- '/games/isaac/run-x64.sh'"
        return (
            f"'{self.wrapper_dir}/steam-launch-wrapper' -- "
            f"'{self.reaper_dir}/reaper' SteamLaunch AppId=250900 -- "
            f"'{self.valve_fex}'/fex-compat-tool {verb} -- "
            f"'{self.slr}'/_v2-entry-point --verb={verb} -- {tail}"
        )

    def test_redirects_real_steam_wrapper_and_reaper_chain(self):
        rec = self.run_shell(self.real_steam_chain('waitforexitandrun'), {
            'STEAM_COMPAT_TOOL_PATHS': f'{self.scout}:{self.slr}:{self.valve_fex}',
            'STEAM_COMPAT_MOUNTS': f'{self.scout}:{self.slr}:{self.valve_fex}',
        })
        self.assertEqual(rec['exe'], f'{self.aurora_fex}/fex-compat-tool')
        self.assertEqual(rec['argv'][:5], [
            'waitforexitandrun', '--', f'{self.slr}/_v2-entry-point', '--verb=waitforexitandrun', '--',
        ])
        self.assertEqual(rec['tool_paths'], f'{self.scout}:{self.slr}:{self.aurora_fex}')
        self.assertEqual(rec['mounts'], f'{self.scout}:{self.slr}:{self.aurora_fex}')
        self.assertIsNone(rec['launch_shell'])

    def test_redirects_run_verb_and_propagates_exit_status(self):
        cmd = f"'{self.valve_fex}'/fex-compat-tool run -- '{self.slr}'/_v2-entry-point --verb=run -- game"
        rec = self.run_shell(cmd, {
            'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
            'STEAM_COMPAT_MOUNTS': f'{self.slr}:{self.valve_fex}',
            'TEST_TOOL_EXIT': '42',
        }, expected=42)
        self.assertEqual(rec['exe'], f'{self.aurora_fex}/fex-compat-tool')
        self.assertEqual(rec['argv'], ['run', '--', f'{self.slr}/_v2-entry-point', '--verb=run', '--', 'game'])
        self.assertEqual(rec['tool_paths'], f'{self.slr}:{self.aurora_fex}')
        self.assertEqual(rec['mounts'], f'{self.slr}:{self.aurora_fex}')

    def test_preserves_quoted_launch_option_containing_valve_fex_path(self):
        quoted_val = f"'{self.valve_fex}'/fex-compat-tool waitforexitandrun -- '{self.slr}'/_v2-entry-point --verb=waitforexitandrun -- "
        cmd = f'FOO="{quoted_val}" {self.real_steam_chain("waitforexitandrun")}'
        rec = self.run_shell(cmd, {
            'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
            'STEAM_COMPAT_MOUNTS': f'{self.slr}:{self.valve_fex}',
        })
        self.assertEqual(rec['exe'], f'{self.aurora_fex}/fex-compat-tool')
        self.assertEqual(rec['foo'], quoted_val)

        other = self.root / 'other-tool'
        other.write_text((self.valve_fex / 'fex-compat-tool').read_text())
        other.chmod(0o755)
        non_fex_cmd = f'FOO="{quoted_val}" \'{other}\' arg1'
        rec = self.run_shell(non_fex_cmd, {
            'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
            'STEAM_COMPAT_MOUNTS': f'{self.slr}:{self.valve_fex}',
        })
        self.assertEqual(rec['exe'], str(other))
        self.assertEqual(rec['foo'], quoted_val)
        self.assertEqual(rec['tool_paths'], f'{self.slr}:{self.valve_fex}')
        self.assertEqual(rec['mounts'], f'{self.slr}:{self.valve_fex}')

    def test_proton_plus_fex_chain_is_never_redirected(self):
        proton_dir = self.steam_dir / 'steamapps/common/Proton - Experimental'
        proton_dir.mkdir(parents=True)
        (proton_dir / 'proton').write_text('#!/bin/sh\n')
        (proton_dir / 'proton').chmod(0o755)

        cmd = self.real_steam_chain('waitforexitandrun', f"'{proton_dir}'/proton waitforexitandrun game.exe")
        rec = self.run_shell(cmd, {
            'STEAM_COMPAT_TOOL_PATHS': f'{proton_dir}:{self.slr}:{self.valve_fex}',
            'STEAM_COMPAT_MOUNTS': f'{proton_dir}:{self.slr}:{self.valve_fex}',
        })
        self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')
        self.assertEqual(rec['tool_paths'], f'{proton_dir}:{self.slr}:{self.valve_fex}')

        for tail in [
            f"'{proton_dir}'/proton waitforexitandrun game.exe",
            f"'{proton_dir}/proton' waitforexitandrun game.exe",
            f'"{proton_dir}/proton" waitforexitandrun game.exe',
            f"'{self.scout}'/scout-on-soldier-entry-point-v2 -- '{proton_dir}/proton' waitforexitandrun game.exe",
            f'"{self.scout}/scout-on-soldier-entry-point-v2" -- "{proton_dir}/proton" waitforexitandrun game.exe',
        ]:
            with self.subTest(tail=tail):
                cmd = self.real_steam_chain('waitforexitandrun', tail)
                rec = self.run_shell(cmd, {
                    'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
                    'STEAM_COMPAT_MOUNTS': f'{self.slr}:{self.valve_fex}',
                })
                self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')
                self.assertEqual(rec['tool_paths'], f'{self.slr}:{self.valve_fex}')

        rec = self.run_shell(
            self.real_steam_chain('waitforexitandrun', "'/games/Proton Pulse/game.x64'"),
            {
                'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
                'STEAM_COMPAT_MOUNTS': f'{self.slr}:{self.valve_fex}',
            },
        )
        self.assertEqual(rec['exe'], f'{self.aurora_fex}/fex-compat-tool')

    def test_leaves_steam_chains_passed_as_arguments_unchanged(self):
        recorder = self.root / 'record-args'
        recorder.write_text((self.valve_fex / 'fex-compat-tool').read_text())
        recorder.chmod(0o755)
        paths = f'{self.slr}:{self.valve_fex}'
        env = {'STEAM_COMPAT_TOOL_PATHS': paths, 'STEAM_COMPAT_MOUNTS': paths}
        command = f"printf '%s\\n' {self.real_steam_chain('run')}"
        original = subprocess.check_output(['/bin/sh', '-c', command], text=True)
        actual = subprocess.check_output(['/bin/bash', str(LAUNCH_SHELL), command], env={**self.env, **env}, text=True)
        self.assertEqual(actual, original)

        for prefix in [f"'{recorder}'", f"'{self.wrapper_dir}/steam-launch-wrapper' -- '{recorder}'"]:
            with self.subTest(prefix=prefix):
                rec = self.run_shell(f"{prefix} {self.real_steam_chain('run')}", env)
                self.assertIn(f'{self.valve_fex}/fex-compat-tool', rec['argv'])
                self.assertEqual(rec['tool_paths'], paths)
                self.assertEqual(rec['mounts'], paths)

    def test_unsupported_verbs_and_non_slr_chains_are_not_redirected(self):
        for cmd in [
            f"'{self.valve_fex}'/fex-compat-tool getcompatpath -- /tmp/save",
            f"'{self.valve_fex}'/fex-compat-tool getnativepath /tmp/save",
            f"'{self.valve_fex}'/fex-compat-tool waitforexitandrun -- /usr/bin/custom-game",
        ]:
            with self.subTest(cmd=cmd):
                rec = self.run_shell(cmd, {
                    'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
                    'STEAM_COMPAT_MOUNTS': f'{self.slr}:{self.valve_fex}',
                })
                self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')
                self.assertEqual(rec['tool_paths'], f'{self.slr}:{self.valve_fex}')

    def test_requires_compat_data_path_and_preserves_custom_fex_config_location(self):
        sentinel_dir = self.root / 'custom-fex-config'
        sentinel_dir.mkdir()
        sentinel = sentinel_dir / 'Config.json'
        sentinel.write_text('{"sentinel": "keep"}\n')

        for override in [
            {'STEAM_COMPAT_DATA_PATH': None},
            {'STEAM_COMPAT_DATA_PATH': ''},
            {'FEX_APP_CONFIG_LOCATION': str(sentinel_dir) + '/'},
        ]:
            with self.subTest(override=override):
                env = {
                    'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
                    'STEAM_COMPAT_MOUNTS': f'{self.slr}:{self.valve_fex}',
                    **override,
                }
                rec = self.run_shell(self.real_steam_chain('waitforexitandrun'), env)
                self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')
                self.assertEqual(rec['tool_paths'], f'{self.slr}:{self.valve_fex}')
                self.assertEqual(sentinel.read_text(), '{"sentinel": "keep"}\n')

        for prefix_cmd in [
            f"FEX_APP_CONFIG_LOCATION='{sentinel_dir}/' {self.real_steam_chain('waitforexitandrun')}",
            f"env -u STEAM_COMPAT_DATA_PATH {self.real_steam_chain('waitforexitandrun')}",
        ]:
            with self.subTest(prefix_cmd=prefix_cmd):
                rec = self.run_shell(prefix_cmd, {
                    'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
                    'STEAM_COMPAT_MOUNTS': f'{self.slr}:{self.valve_fex}',
                })
                self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')
                self.assertEqual(rec['tool_paths'], f'{self.slr}:{self.valve_fex}')
                self.assertEqual(sentinel.read_text(), '{"sentinel": "keep"}\n')

    def test_opt_out_timing_before_steam_vs_in_command_string(self):
        env = {
            'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
            'STEAM_COMPAT_MOUNTS': f'{self.slr}:{self.valve_fex}',
        }
        rec = self.run_shell(self.real_steam_chain('run'), {**env, 'OMARCHY_STEAM_USE_VALVE_FEX': '1'})
        self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')

        rec = self.run_shell(f"OMARCHY_STEAM_USE_VALVE_FEX=1 {self.real_steam_chain('run')}", env)
        self.assertEqual(rec['exe'], f'{self.aurora_fex}/fex-compat-tool')

    def test_unusable_tool_keeps_valve_command_and_paths(self):
        paths = f'{self.slr}:{self.valve_fex}'
        colon_dir = self.root / 'Aurora:beta'
        shutil.copytree(self.aurora_fex, colon_dir, symlinks=True)
        link = self.aurora_fex / 'fex-compat-tool'
        link.unlink()
        link.symlink_to('FEXCompatTool\n')

        for tool in [colon_dir, self.aurora_fex]:
            with self.subTest(tool=tool):
                rec = self.run_shell(self.real_steam_chain('run'), {
                    'AURORA_FEX_STEAM_TOOL': str(tool),
                    'STEAM_COMPAT_TOOL_PATHS': paths,
                    'STEAM_COMPAT_MOUNTS': paths,
                })
                self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')
                self.assertEqual(rec['tool_paths'], paths)
                self.assertEqual(rec['mounts'], paths)

    def test_wrong_symlink_target_and_legacy_file_are_skipped(self):
        (self.aurora_fex / 'other').write_text('#!/bin/sh\n')
        (self.aurora_fex / 'other').chmod(0o755)
        (self.aurora_fex / 'fex-compat-tool').unlink()
        (self.aurora_fex / 'fex-compat-tool').symlink_to('other')
        rec = self.run_shell(self.real_steam_chain('waitforexitandrun'), {
            'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
        })
        self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')

        (self.aurora_fex / 'fex-compat-tool').unlink()
        (self.aurora_fex / 'fex-compat-tool').write_text('#!/bin/sh\n')
        (self.aurora_fex / 'fex-compat-tool').chmod(0o755)
        rec = self.run_shell(self.real_steam_chain('waitforexitandrun'), {
            'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
        })
        self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')

    def test_colon_list_preserves_empty_fields_rejects_newlines_and_drops_usr_mounts(self):
        rec = self.run_shell(self.real_steam_chain('waitforexitandrun'), {
            'STEAM_COMPAT_TOOL_PATHS': f':{self.slr}:{self.valve_fex}:',
            'STEAM_COMPAT_MOUNTS': f':{self.slr}:{self.valve_fex}:',
        })
        self.assertEqual(rec['exe'], f'{self.aurora_fex}/fex-compat-tool')
        self.assertEqual(rec['tool_paths'], f':{self.slr}:{self.aurora_fex}:')
        self.assertEqual(rec['mounts'], f':{self.slr}:{self.aurora_fex}:')

        nl_mounts = f'{self.slr}:{self.valve_fex}\n/extra'
        rec = self.run_shell(self.real_steam_chain('waitforexitandrun'), {
            'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{self.valve_fex}',
            'STEAM_COMPAT_MOUNTS': nl_mounts,
        })
        self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')
        self.assertEqual(rec['mounts'], nl_mounts)

        script = (
            f'source {str(LAUNCH_SHELL)!r}\n'
            'printf "%s\\n" "$(replace_colon_path "/a:/v:/b" "/v" "/usr/share/steam/compatibilitytools.d/fex-aurora" 1)"\n'
            'printf "%s\\n" "$(replace_colon_path "/v" "/v" "/usr/share/steam/compatibilitytools.d/fex-aurora" 1)"\n'
            'printf "%s\\n" "$(replace_colon_path ":/v:" "/v" "/usr/share/steam/compatibilitytools.d/fex-aurora" 1)"\n'
        )
        res = subprocess.run(['/bin/bash', '-c', script], capture_output=True, text=True, check=True)
        self.assertEqual(res.stdout.splitlines(), ['/a:/b', '', ':'])

    def test_apostrophe_in_valve_path_falls_back_cleanly(self):
        apos_fex = self.root / "Bob's Library/steamapps/common/FEX-Emu"
        apos_fex.mkdir(parents=True)
        (apos_fex / 'fex-compat-tool').write_text((self.valve_fex / 'fex-compat-tool').read_text())
        (apos_fex / 'fex-compat-tool').chmod(0o755)
        cmd = f"'{str(apos_fex).replace(chr(39), chr(39) + chr(92) + chr(39) + chr(39))}'/fex-compat-tool run -- game"
        rec = self.run_shell(cmd, {
            'STEAM_COMPAT_TOOL_PATHS': f'{self.slr}:{apos_fex}',
            'STEAM_COMPAT_MOUNTS': f'{self.slr}:{apos_fex}',
        })
        self.assertEqual(rec['exe'], f'{apos_fex}/fex-compat-tool')
        self.assertEqual(rec['tool_paths'], f'{self.slr}:{apos_fex}')


if __name__ == '__main__':
    unittest.main()
