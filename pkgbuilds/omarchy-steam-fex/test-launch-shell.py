#!/usr/bin/env python3
"""Offline launch shell tests: fake Steam wrapper, reaper and FEX tools, real Bash."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


LAUNCH_SHELL = Path(__file__).with_name('omarchy-steam-launch-shell')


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
        self.scout = self.steam_dir / 'steamapps/common/SteamLinuxRuntime'
        self.compat_data = self.steam_dir / 'steamapps/compatdata/250900'
        # Steam passes its own directory unquoted, so it cannot contain spaces.
        self.wrapper_dir = self.root / 'Steam/linuxarm64'
        self.wrapper_dir.mkdir(parents=True)
        self.reaper_dir = self.root / 'Steam/steamrtarm64'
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
        'launch_shell': os.environ.get('STEAM_GAME_LAUNCH_SHELL'),
        'foo': os.environ.get('FOO'),
        'fex_config': os.environ.get('STEAM_COMPAT_FEX_CONFIG'),
    }}, fh)
sys.exit(int(os.environ.get('TEST_TOOL_EXIT', '0')))
"""
        for tool_dir, name in [(self.valve_fex, 'fex-compat-tool'), (self.aurora_fex, 'FEXCompatTool')]:
            p = tool_dir / name
            p.write_text(tool_stub)
            p.chmod(0o755)
        (self.aurora_fex / 'fex-compat-tool').symlink_to('FEXCompatTool')

        self.paths = f'{self.slr}:{self.valve_fex}'
        self.aurora_paths = f'{self.slr}:{self.aurora_fex}'
        self.env = {
            'PATH': '/usr/bin:/bin',
            'AURORA_FEX_STEAM_TOOL': str(self.aurora_fex),
            'STEAM_COMPAT_DATA_PATH': str(self.compat_data),
            'STEAM_GAME_LAUNCH_SHELL': str(LAUNCH_SHELL),
            'STEAM_COMPAT_TOOL_PATHS': self.paths,
        }

    def run_shell(self, command, extra_env=None, expected=0):
        env = dict(self.env)
        if extra_env:
            for k, v in extra_env.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v
        self.out.unlink(missing_ok=True)
        result = subprocess.run(['/bin/bash', str(LAUNCH_SHELL), command], env=env,
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, expected, result.stderr)
        return json.loads(self.out.read_text())

    def steam_chain(self, verb='waitforexitandrun', tail=None):
        if tail is None:
            tail = f"'{self.scout}'/scout-on-soldier-entry-point-v2 --  '/games/isaac/run-x64.sh'"
        return (
            f"{self.wrapper_dir}/steam-launch-wrapper -- "
            f"{self.reaper_dir}/reaper SteamLaunch AppId=250900 -- "
            f"'{self.valve_fex}'/fex-compat-tool {verb} -- "
            f"'{self.slr}'/_v2-entry-point --verb={verb} -- {tail}"
        )

    def assert_aurora(self, rec):
        self.assertEqual(rec['exe'], f'{self.aurora_fex}/fex-compat-tool')
        self.assertEqual(rec['tool_paths'], self.aurora_paths)

    def assert_valve(self, rec):
        self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')
        self.assertEqual(rec['tool_paths'], self.paths)

    def test_redirects_steam_wrapper_and_reaper_chain(self):
        paths = f'{self.scout}:{self.paths}'
        rec = self.run_shell(self.steam_chain(), {'STEAM_COMPAT_TOOL_PATHS': paths})
        self.assertEqual(rec['exe'], f'{self.aurora_fex}/fex-compat-tool')
        self.assertEqual(rec['argv'], [
            'waitforexitandrun', '--', f'{self.slr}/_v2-entry-point', '--verb=waitforexitandrun', '--',
            f'{self.scout}/scout-on-soldier-entry-point-v2', '--', '/games/isaac/run-x64.sh',
        ])
        self.assertEqual(rec['tool_paths'], f'{self.scout}:{self.aurora_paths}')
        self.assertIsNone(rec['launch_shell'])

    def test_redirects_optional_steam_arguments(self):
        for before, after in [
            ('/steam-launch-wrapper -- ', '/steam-launch-wrapper --oom-score-adjust 900 -- '),
            ('AppId=250900 -- ', 'AppId=250900 Install=1 -- '),
        ]:
            with self.subTest(after=after):
                command = self.steam_chain().replace(before, after)
                self.assertIn(after, command)
                self.assert_aurora(self.run_shell(command))

    def test_redirects_run_verb_and_propagates_exit_status(self):
        command = f"'{self.valve_fex}'/fex-compat-tool run -- '{self.slr}'/_v2-entry-point --verb=run -- game"
        rec = self.run_shell(command, {'TEST_TOOL_EXIT': '42'}, expected=42)
        self.assert_aurora(rec)
        self.assertEqual(rec['argv'], ['run', '--', f'{self.slr}/_v2-entry-point', '--verb=run', '--', 'game'])

    def test_redirects_after_plain_assignments(self):
        chain = self.steam_chain('run')
        for command in [
            f' {chain}', f'FOO=1 {chain}', f'FOO=1  BAR=2 {chain}', f'FOO=1\tBAR=2 {chain}',
            f' FOO=1 {chain}', f'BAR= FOO=1 {chain}', f"BAR='a b'\\''c' FOO=1 {chain}",
        ]:
            with self.subTest(command=command):
                rec = self.run_shell(command)
                self.assert_aurora(rec)
                self.assertEqual(rec['foo'], '1' if 'FOO=1' in command else None)

    def test_expanded_or_reserved_assignments_are_not_redirected(self):
        for assignment in [
            'FOO=1&&BAR=2', 'FOO=$HOME', 'FOO="$HOME"', 'FOO=`id`', f"STEAM_COMPAT_TOOL_PATHS='{self.slr}'",
            f'STEAM_COMPAT_DATA_PATH={self.root}',
        ]:
            with self.subTest(assignment=assignment):
                rec = self.run_shell(f'{assignment} {self.steam_chain("run")}')
                self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')

    def test_preserves_quoted_launch_option_containing_valve_fex_path(self):
        quoted = f"'{self.valve_fex}'/fex-compat-tool run -- '{self.slr}'/_v2-entry-point --verb=run -- "
        rec = self.run_shell(f'FOO="{quoted}" {self.steam_chain()}')
        self.assert_aurora(rec)
        self.assertEqual(rec['foo'], quoted)

        other = self.root / 'other-tool'
        shutil.copy(self.valve_fex / 'fex-compat-tool', other)
        rec = self.run_shell(f'FOO="{quoted}" \'{other}\' arg1')
        self.assertEqual(rec['exe'], str(other))
        self.assertEqual(rec['foo'], quoted)
        self.assertEqual(rec['tool_paths'], self.paths)

    def test_proton_is_never_redirected(self):
        proton = self.steam_dir / 'steamapps/common/Proton - Experimental'
        self.assert_valve(self.run_shell(self.steam_chain(tail=f"'{proton}'/proton waitforexitandrun game.exe")))
        self.assert_aurora(self.run_shell(self.steam_chain(tail="'/games/Proton Pulse/game.x64' /proton arg")))

    def test_leaves_steam_chains_passed_as_arguments_unchanged(self):
        chain = self.steam_chain('run')
        command = f"printf '%s\\n' {chain}"
        original = subprocess.check_output(['/bin/sh', '-c', command], text=True)
        actual = subprocess.check_output(['/bin/bash', str(LAUNCH_SHELL), command], env=self.env, text=True)
        self.assertEqual(actual, original)

        recorder = self.root / 'record-args'
        shutil.copy(self.valve_fex / 'fex-compat-tool', recorder)
        for prefix in [f"'{recorder}'", f"{self.wrapper_dir}/steam-launch-wrapper -- '{recorder}'"]:
            with self.subTest(prefix=prefix):
                rec = self.run_shell(f'{prefix} {chain}')
                self.assertIn(f'{self.valve_fex}/fex-compat-tool', rec['argv'])
                self.assertEqual(rec['tool_paths'], self.paths)

    def test_other_commands_are_not_redirected(self):
        fex = f"'{self.valve_fex}'/fex-compat-tool"
        for command in [
            f'{fex} getcompatpath -- /tmp/save',
            f'{fex} getnativepath /tmp/save',
            f'{fex} waitforexitandrun -- /usr/bin/custom-game',
            f"{fex} run -- '/games/other'/_v2-entry-point --verb=run -- game",
            f'env -u STEAM_COMPAT_DATA_PATH {self.steam_chain()}',
        ]:
            with self.subTest(command=command):
                self.assert_valve(self.run_shell(command))

    def test_requires_compat_data_path(self):
        for value in [None, '']:
            with self.subTest(value=value):
                self.assert_valve(self.run_shell(self.steam_chain(), {'STEAM_COMPAT_DATA_PATH': value}))

    def test_requires_valve_fex_in_tool_paths(self):
        for paths in [None, str(self.slr)]:
            with self.subTest(paths=paths):
                rec = self.run_shell(self.steam_chain(), {'STEAM_COMPAT_TOOL_PATHS': paths})
                self.assertEqual(rec['exe'], f'{self.valve_fex}/fex-compat-tool')
                self.assertEqual(rec['tool_paths'], paths)

    def test_unsets_only_empty_fex_options_for_aurora(self):
        for value, expected in [('', None), ('TSOEnabled:1', 'TSOEnabled:1')]:
            with self.subTest(value=value):
                rec = self.run_shell(self.steam_chain(), {'STEAM_COMPAT_FEX_CONFIG': value})
                self.assert_aurora(rec)
                self.assertEqual(rec['fex_config'], expected)
        rec = self.run_shell(self.steam_chain(tail="'/p'/proton run game.exe"), {'STEAM_COMPAT_FEX_CONFIG': ''})
        self.assert_valve(rec)
        self.assertEqual(rec['fex_config'], '')

    def test_unusable_aurora_tool_keeps_valve(self):
        tools = [self.root / 'missing', os.path.relpath(self.aurora_fex)]
        for name in ['Aurora:beta', "Bob's Aurora"]:
            tools.append(shutil.copytree(self.aurora_fex, self.root / name, symlinks=True))
        for tool in tools:
            with self.subTest(tool=tool):
                self.assert_valve(self.run_shell(self.steam_chain(), {'AURORA_FEX_STEAM_TOOL': str(tool)}))

    def test_keeps_empty_tool_path_entries(self):
        rec = self.run_shell(self.steam_chain(), {'STEAM_COMPAT_TOOL_PATHS': f':{self.paths}:'})
        self.assertEqual(rec['tool_paths'], f':{self.aurora_paths}:')

    def test_other_argument_counts_go_to_sh(self):
        result = subprocess.run(
            ['/bin/bash', str(LAUNCH_SHELL), '-c', 'printf "%s|" "$0" "$@"', 'name', 'a b'],
            env=self.env, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, 'name|a b|')

    def test_apostrophe_in_valve_path_keeps_valve(self):
        valve_fex = self.root / "Bob's Library/steamapps/common/FEX-Emu"
        shutil.copytree(self.valve_fex, valve_fex)
        quoted = str(valve_fex).replace("'", "'\\''")
        paths = f'{self.slr}:{valve_fex}'
        rec = self.run_shell(
            f"'{quoted}'/fex-compat-tool run -- '{self.slr}'/_v2-entry-point --verb=run -- game",
            {'STEAM_COMPAT_TOOL_PATHS': paths})
        self.assertEqual(rec['exe'], f'{valve_fex}/fex-compat-tool')
        self.assertEqual(rec['tool_paths'], paths)


if __name__ == '__main__':
    unittest.main()
