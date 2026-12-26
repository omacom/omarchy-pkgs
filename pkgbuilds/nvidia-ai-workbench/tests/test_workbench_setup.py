"""Setup must validate everything before it changes ~/.nvwb, and needs only its own unit."""
import contextlib
import io
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import yaml
from helpers import load_script
from spark_engine import USER_MARKER


class SetupOrdering(unittest.TestCase):
    def setUp(self):
        self.module = load_script('nvwb-spark-setup')
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name) / 'tester'
        self.base = self.home / '.nvwb'
        self.base.mkdir(parents=True, mode=0o700)
        self.calls = []
        self.contexts = []
        marker = self.home / USER_MARKER
        marker.parent.mkdir(parents=True)
        marker.touch()
        self.daemon = self.home / '.config/docker/daemon.json'
        self.daemon.parent.mkdir(parents=True)
        self.daemon.write_text('{"log-driver":"json-file","features":{"cdi":true}}\n')
        self.docker = {'ServerVersion': '29', 'SecurityOptions': ['name=rootless'],
                       'Runtimes': {'nvidia': {'path': 'nvidia-container-runtime'}},
                       'ContainersRunning': 0, 'ContainersPaused': 0}
        self.vendor = {'configuration': {'container': {'runtime': 'docker', 'buildtime': 'docker'}},
                       'hostState': {'gitVersion': '2', 'gitLFSVersion': '3', 'dockerClientVersion': '29',
                                     'dockerServerVersion': '29', 'dockerIsRunning': True, 'needDockerGroupAddition': True,
                                     'nvidiaRuntimeIsConfigured': True, 'containerToolkitVersion': '1.20.3',
                                     'gpuDevices': [{'name': 'GB10'}], 'gpuDriverMissing': False}}
        self.legacy_state = 'inactive'
        self.cdi = {'kind': 'nvidia.com/gpu', 'devices': [{'name': '0'}]}
        self.restart_loads_runtime = True
        self.drop_feature = False
        lstat = Path.lstat

        def fixture_lstat(path):
            if str(path) == '/run/user/1000/docker.sock':
                return SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=1000)
            return lstat(path)

        self.patches = [
            patch.object(self.module, 'HOME_ROOT', Path(self.temp.name)),
            patch.object(self.module.Path, 'home', return_value=self.home),
            patch.object(self.module.getpass, 'getuser', return_value='tester'),
            patch.object(self.module.os, 'geteuid', return_value=1000),
            patch.dict(os.environ, DOCKER_CONTEXT='remote', DOCKER_HOST='tcp://remote'),
            patch.object(self.module, 'gb10_present', return_value=True),
            patch.object(Path, 'lstat', fixture_lstat),
            patch.object(self.module.subprocess, 'run', side_effect=self.fake_run),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.temp.cleanup()

    def snapshot(self):
        return {str(p.relative_to(self.home)): (os.readlink(p) if p.is_symlink() else p.read_bytes())
                for p in self.home.rglob('*') if p.is_symlink() or p.is_file()}

    def fake_run(self, argv, **kwargs):
        self.calls.append(argv)
        self.assertNotIn('DOCKER_CONTEXT', os.environ)
        self.assertEqual(os.environ['DOCKER_HOST'], 'unix:///run/user/1000/docker.sock')
        self.assertNotIn(argv[0], ('/usr/bin/sudo', '/usr/bin/newgrp', '/usr/bin/usermod'))
        if argv[1] == 'show':
            return subprocess.CompletedProcess(argv, 0, stdout=self.legacy_state)
        if argv[0] == '/usr/bin/systemctl':
            self.assertEqual(argv[1], '--user')
            if argv[2] == 'restart' and self.restart_loads_runtime:
                self.docker['Runtimes']['nvidia'] = {'path': self.module.RUNTIME}
        if argv[0] == '/usr/bin/nvidia-ctk':
            if argv[1] == 'cdi':
                return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.cdi))
            staged = Path(next(a.split('=', 1)[1] for a in argv if a.startswith('--config=')))
            self.assertTrue(staged.is_relative_to(self.daemon.parent))
            data = json.loads(staged.read_text())
            data['runtimes'] = {'nvidia': {'path': self.module.RUNTIME, 'args': []}}
            if self.drop_feature:
                del data['features']
            staged.write_text(json.dumps(data))
        if argv[0] == '/usr/bin/docker':
            self.assertEqual(argv[1:3], ['--host', 'unix:///run/user/1000/docker.sock'])
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.docker))
        if argv == [self.module.LINKS['wb-svc'], 'info']:
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(self.vendor))
        if argv[1:4] == ['list', 'contexts', '-o']:
            self.assertEqual(argv[0], self.module.CLI, 'contexts must be listed through the packaged CLI')
            self.assertEqual(self.snapshot(), self.before, 'nothing may change before the context check')
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps({'result': self.contexts}), stderr='')
        return subprocess.CompletedProcess(argv, 0, stdout='', stderr='')

    def test_invalid_nested_configuration_and_link_directory_do_not_write(self):
        for text in ('[]\n', 'container: []\n', 'service: null\n', 'service:\n  working_dir: /other\n'):
            (self.base / 'config.yaml').write_text(text)
            self.before = self.snapshot()
            with self.assertRaises(SystemExit):
                self.module.main([])
            self.assertEqual(self.snapshot(), self.before)
            self.assertEqual(self.calls, [])
        (self.base / 'config.yaml').write_text('{}\n')
        (self.base / 'bin' / 'nvwb-cli').mkdir(parents=True)
        self.before = self.snapshot()
        with self.assertRaises(SystemExit):
            self.module.main([])
        self.assertFalse((self.base / 'spark-backups').exists())

    def test_vendor_failure_has_backups_of_contexts_and_shell_before_mutation(self):
        (self.base / 'contexts.json').write_text('{"original": true}\n')
        (self.home / '.bashrc').write_text('# original shell\n')
        self.before = self.snapshot()
        original = self.fake_run
        def failing(argv, **kwargs):
            if 'create' in argv:
                (self.base / 'contexts.json').write_text('{"partial": true}\n')
                raise subprocess.CalledProcessError(9, argv)
            return original(argv, **kwargs)
        with patch.object(self.module.subprocess, 'run', side_effect=failing):
            with self.assertRaises(subprocess.CalledProcessError):
                self.module.main([])
        backup = next((self.base / 'spark-backups').iterdir())
        self.assertEqual((backup / 'contexts.json').read_text(), '{"original": true}\n')
        self.assertEqual((backup / '.bashrc').read_text(), '# original shell\n')
        self.assertFalse(any(argv[0] == '/usr/bin/sudo' for argv in self.calls))

    def test_conflicting_context_leaves_state_untouched(self):
        (self.base / 'config.yaml').write_text('container:\n  runtime: docker\nextra: keep\n')
        (self.base / 'bin').mkdir()
        (self.base / 'bin/nvwb-cli').write_bytes(b'vendor binary')
        self.contexts = [{'name': 'local', 'hostname': 'localhost', 'workbenchDir': '/srv/other-workbench'}]
        self.before = self.snapshot()
        with self.assertRaises(SystemExit) as raised:
            self.module.main([])
        self.assertIn('points elsewhere', str(raised.exception))
        self.assertEqual(self.snapshot(), self.before)
        self.assertFalse((self.base / 'spark-backups').exists())
        self.assertFalse(any('sudo' in argv[0] for argv in self.calls))

    def test_non_docker_runtime_is_refused_before_any_command(self):
        (self.base / 'config.yaml').write_text('container:\n  runtime: podman\n')
        self.before = self.snapshot()
        with self.assertRaises(SystemExit):
            self.module.main([])
        self.assertEqual(self.calls, [])
        self.assertEqual(self.snapshot(), self.before)

    def test_clean_setup_backs_up_and_manages_only_its_unit(self):
        (self.base / 'config.yaml').write_text('extra: keep\n')
        (self.base / 'bin').mkdir()
        (self.base / 'bin/nvwb-cli').write_bytes(b'vendor binary')
        (self.base / 'bin/wb-svc.spark-new').symlink_to('/stale')
        (self.home / '.bashrc').write_text('# shell\n')
        self.before = self.snapshot()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.module.main([]), 0)
        self.assertFalse((self.base / 'bin/wb-svc.spark-new').is_symlink())
        self.assertEqual(json.loads((self.base / 'inventory.json').read_text()), [])
        config = yaml.safe_load((self.base / 'config.yaml').read_text())
        self.assertEqual(config['extra'], 'keep')
        self.assertEqual(config['container'], {'runtime': 'docker', 'buildtime': 'docker'})
        self.assertEqual(config['service']['working_dir'], str(self.base))
        self.assertEqual((self.base / 'config.yaml').stat().st_mode & 0o777, 0o600)
        for name, target in self.module.LINKS.items():
            self.assertEqual(os.readlink(self.base / 'bin' / name), target)
        backups = list((self.base / 'spark-backups').iterdir())
        self.assertEqual(len(backups), 1)
        self.assertEqual((backups[0] / 'config.yaml').read_text(), 'extra: keep\n')
        self.assertEqual((backups[0] / 'nvwb-cli').read_bytes(), b'vendor binary')
        self.assertEqual((backups[0] / '.bashrc').read_text(), '# shell\n')
        cli = str(self.base / 'bin/nvwb-cli')
        self.assertIn([cli, 'create', 'context', 'local', 'localhost', '--context-workbench-dir', str(self.base),
                       '--description', 'Native Arch ARM'], self.calls)
        self.assertIn([cli, 'internal', 'install-hook', 'tester', str(os.getuid()), str(os.getgid())], self.calls)
        self.assertIn(['/usr/bin/systemctl', '--user', 'enable', 'nvwb-spark.service'], self.calls)
        self.assertFalse(any('restart' in argv for argv in self.calls))
        self.assertEqual((self.base / 'spark-ready').read_text(), 'rootless\n')
        self.assertFalse(any('daemon-reload' in argv for argv in self.calls))

    def test_existing_inventory_is_preserved(self):
        inventory = self.base / 'inventory.json'
        original = '[{"name": "existing-project", "path": "/home/tester/project"}]\n'
        inventory.write_text(original)
        self.before = self.snapshot()
        with contextlib.redirect_stdout(io.StringIO()):
            self.module.main([])
        self.assertEqual(inventory.read_text(), original)

    def test_existing_local_context_is_reused_and_service_started(self):
        self.contexts = [{'name': 'local', 'hostname': 'localhost', 'workbenchDir': str(self.base)}]
        self.before = self.snapshot()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.module.main([]), 0)
        self.assertFalse(any('create' in argv for argv in self.calls))
        self.assertIn([self.module.CLI, 'internal', 'ensure-context-ready', 'local'], self.calls)

    def test_legacy_backend_or_missing_cdi_blocks_cutover_without_writes(self):
        self.before = self.snapshot()
        self.legacy_state = 'active'
        with self.assertRaisesRegex(SystemExit, 'stop the previous'):
            self.module.main(['--configure-runtime'])
        self.legacy_state = 'inactive'
        self.cdi['devices'] = []
        with self.assertRaisesRegex(SystemExit, 'discover a GPU'):
            self.module.main(['--configure-runtime'])
        self.assertEqual(self.snapshot(), self.before)

    def test_registration_requires_consent_and_an_idle_daemon(self):
        self.docker['Runtimes'] = {}
        self.before = self.snapshot()
        with self.assertRaisesRegex(SystemExit, '--configure-runtime'):
            self.module.main([])
        self.docker['ContainersRunning'] = 1
        with self.assertRaisesRegex(SystemExit, 'stop your containers'):
            self.module.main(['--configure-runtime'])
        self.assertEqual(self.snapshot(), self.before)
        self.assertFalse(any('restart' in argv for argv in self.calls))

    def test_registration_preserves_user_settings_and_rechecks_runtime(self):
        self.docker['Runtimes'] = {}
        self.before = self.snapshot()
        original = self.daemon.read_bytes()
        self.restart_loads_runtime = False
        with self.assertRaisesRegex(SystemExit, 'did not load'):
            self.module.main(['--configure-runtime'])
        self.assertFalse((self.base / 'spark-ready').exists())
        backup = next((self.base / 'spark-backups').iterdir())
        self.assertEqual((backup / 'daemon.json').read_bytes(), original)
        updated = json.loads(self.daemon.read_text())
        self.assertEqual(updated.pop('runtimes')['nvidia']['path'], '/usr/bin/nvidia-container-runtime')
        self.assertEqual(updated, json.loads(original))
        self.before = self.snapshot()
        self.restart_loads_runtime = True
        self.module.main(['--configure-runtime'])
        self.assertEqual((self.base / 'spark-ready').read_text(), 'rootless\n')
        self.assertIn(['/usr/bin/systemctl', '--user', 'restart', 'docker.service'], self.calls)

    def test_toolkit_setting_loss_is_rejected_before_replacing_daemon_json(self):
        self.docker['Runtimes'] = {}
        self.drop_feature = True
        self.before = self.snapshot()
        with self.assertRaisesRegex(SystemExit, 'unexpected Docker configuration'):
            self.module.main(['--configure-runtime'])
        self.assertEqual(self.snapshot(), self.before)
        self.assertFalse(any('restart' in argv for argv in self.calls))

    def test_failed_vendor_probe_never_marks_ready(self):
        self.vendor['hostState']['gpuDevices'] = []
        self.before = self.snapshot()
        with self.assertRaisesRegex(SystemExit, 'did not verify'):
            self.module.main([])
        self.assertFalse((self.base / 'spark-ready').exists())
        self.assertFalse(any('enable' in argv for argv in self.calls))

    def test_fresh_install_with_null_context_listing_creates_local_context(self):
        # The vendor CLI reports {"result": null} when no context exists yet.
        self.contexts = None
        self.before = self.snapshot()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.module.main([]), 0)
        self.assertTrue(any('create' in argv for argv in self.calls), 'a local context must be created')


if __name__ == '__main__':
    unittest.main()
