"""No privilege grants or fallback from a user daemon to the system socket."""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from helpers import load_script
import spark_engine

module = load_script('nvwb-spark-setup')


class Platform(unittest.TestCase):
    def devices(self, root, *ids):
        for index, (vendor, device) in enumerate(ids):
            path = root / f'0000:0{index}:00.0'
            path.mkdir()
            (path / 'vendor').write_text(vendor + '\n')
            (path / 'device').write_text(device + '\n')
        (root / 'no-ids').mkdir()
        return root

    def test_only_the_gb10_gpu_counts(self):
        with tempfile.TemporaryDirectory() as temp:
            self.assertTrue(module.gb10_present(self.devices(Path(temp), ('0x8086', '0x2e12'), ('0x10de', '0x2e12'))))
        with tempfile.TemporaryDirectory() as temp:
            self.assertFalse(module.gb10_present(self.devices(Path(temp), ('0x10de', '0x2e06'), ('0x8086', '0x2e12'))))

    def test_other_machines_are_refused_before_any_change(self):
        with patch.object(module.os, 'geteuid', return_value=1000), patch.object(module, 'gb10_present', return_value=False), \
                patch.object(module.subprocess, 'run') as run:
            with self.assertRaisesRegex(SystemExit, 'GB10'):
                module.preflight('alice', Path('/home/alice'), True)
            run.assert_not_called()


class Authorization(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name) / 'alice'
        self.machine = Path(temp.name) / 'machine'
        self.machine.mkdir()
        self.marker = self.home / spark_engine.USER_MARKER
        self.marker.parent.mkdir(parents=True)
        self.ready = self.home / '.nvwb/spark-ready'
        self.ready.parent.mkdir()
        self.enterContext(patch.object(spark_engine, 'MACHINE', self.machine))
        self.enterContext(patch.object(os, 'geteuid', return_value=1001))
        self.enterContext(patch.dict(os.environ, DOCKER_HOST='tcp://elsewhere', DOCKER_CONTEXT='remote',
                                    DOCKER_TLS_VERIFY='1', XDG_RUNTIME_DIR='/run/user/9999'))
        self.run_command = self.enterContext(patch.object(subprocess, 'run'))

    def test_missing_or_incomplete_migration_never_selects_system_docker(self):
        with self.assertRaises(SystemExit):
            spark_engine.Engine(self.home)
        self.ready.write_text('1\n')
        for name in ('enabled', 'migration-owner'):
            marker = self.machine / name
            marker.touch()
            with self.assertRaises(SystemExit):
                spark_engine.Engine(self.home)
            marker.unlink()
        self.ready.write_text('rootless\n')
        with self.assertRaises(SystemExit):
            spark_engine.Engine(self.home)
        self.run_command.assert_not_called()

    def test_existing_legacy_service_stays_pinned_until_account_initialization(self):
        self.ready.write_text('1\n')
        legacy = spark_engine.Engine(self.home)
        self.assertEqual(os.environ['DOCKER_HOST'], 'unix:///run/docker.sock')
        legacy.control('stop')
        self.run_command.assert_called_once_with(['/usr/bin/sudo', '-n', '/usr/bin/systemctl', 'stop', 'nvwb-spark@alice.service'])
        self.marker.touch()
        user = spark_engine.Engine(self.home)
        self.assertFalse(user.configured)
        self.assertEqual(os.environ['DOCKER_HOST'], 'unix:///run/user/1001/docker.sock')
        user.control('start')
        self.run_command.assert_called_with(['/usr/bin/systemctl', '--user', 'start', 'nvwb-spark.service'])

    def test_root_or_wrong_socket_owner_cannot_probe_user_engine(self):
        self.marker.touch()
        with patch.object(os, 'geteuid', return_value=0), self.assertRaises(SystemExit):
            spark_engine.Engine(self.home)
        engine = spark_engine.Engine(self.home)
        for mode, uid in ((stat.S_IFSOCK, 0), (stat.S_IFLNK, 1001), (stat.S_IFREG, 1001)):
            with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_mode=mode, st_uid=uid)), self.assertRaises(SystemExit):
                engine.info()
        self.run_command.assert_not_called()

    def test_user_endpoint_rejects_rootful_server_and_ambient_context(self):
        self.marker.touch()
        engine = spark_engine.Engine(self.home)
        self.assertNotIn('DOCKER_CONTEXT', os.environ)
        self.assertNotIn('DOCKER_TLS_VERIFY', os.environ)
        self.run_command.return_value.stdout = json.dumps({'ServerVersion': '29', 'SecurityOptions': ['name=seccomp']})
        with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=1001)):
            with self.assertRaisesRegex(SystemExit, 'expected Docker daemon'):
                engine.info()
        self.assertEqual(self.run_command.call_args.args[0][:3], ['/usr/bin/docker', '--host', 'unix:///run/user/1001/docker.sock'])
