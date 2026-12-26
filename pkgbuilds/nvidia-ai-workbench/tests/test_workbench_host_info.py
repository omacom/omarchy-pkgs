import contextlib
import copy
import io
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from helpers import load_script
from spark_engine import USER_MARKER
m = load_script('wb-svc-spark')


class NativeHostInfo(unittest.TestCase):
    def test_native_readiness_requires_every_capability(self):
        ready = {'configuration': {'container': {'runtime': 'docker', 'buildtime': 'docker'}},
                 'hostState': {'gitVersion': '2', 'gitLFSVersion': '3', 'dockerClientVersion': '29',
                 'dockerServerVersion': '29', 'dockerIsRunning': True, 'needDockerGroupAddition': False,
                 'nvidiaRuntimeIsConfigured': True, 'containerToolkitVersion': '1.20',
                 'gpuDevices': [{'name': 'GB10'}], 'gpuDriverMissing': False}}
        self.assertTrue(m.native_ready(ready))
        for key in ready['hostState']:
            broken = copy.deepcopy(ready)
            del broken['hostState'][key]
            with self.subTest(missing=key): self.assertFalse(m.native_ready(broken))
        ready['configuration']['container']['runtime'] = 'podman'
        self.assertFalse(m.native_ready(ready))

    def test_start_probe_backend_and_desktop_share_only_the_user_engine(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        home = Path(temp)
        marker = home / USER_MARKER
        marker.parent.mkdir(parents=True)
        marker.touch()
        base = home / '.nvwb'
        base.mkdir()
        (base / 'spark-ready').write_text('rootless\n')
        (base / 'config.yaml').write_text('container:\n  runtime: docker\n')
        self.enterContext(patch.object(Path, 'home', return_value=home))
        self.enterContext(patch.object(os, 'geteuid', return_value=1000))
        self.enterContext(patch.object(Path, 'lstat', return_value=SimpleNamespace(st_uid=1000, st_mode=stat.S_IFSOCK)))
        run = self.enterContext(patch.object(m.subprocess, 'run'))
        run.return_value.stdout = json.dumps({'ServerVersion': '29', 'SecurityOptions': ['name=rootless'],
                                              'Runtimes': {'nvidia': {'path': 'nvidia-container-runtime'}}})
        execute = self.enterContext(patch.object(os, 'execv', side_effect=SystemExit(0)))
        self.enterContext(patch.object(os, 'execlp', side_effect=AssertionError('unexpected first-run')))
        for name, args in [('wb-svc-spark', ['start-container-tool']),
                           ('wb-svc-spark', ['-service-dir', str(base), '-port', '10001', 'serve']),
                           ('nvidia-ai-workbench-spark', [])]:
            with self.subTest(args=args), patch.dict(os.environ, DOCKER_CONTEXT='remote', DOCKER_HOST='tcp://remote'), \
                    patch.object(m.sys, 'argv', [name, *args]):
                if args == ['start-container-tool']:
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        self.assertEqual(m.main(), 0)
                    self.assertEqual(out.getvalue().strip(), '29')
                    self.assertEqual(run.call_args.args[0][1:3], ['--host', 'unix:///run/user/1000/docker.sock'])
                else:
                    with self.assertRaises(SystemExit) as exit_status:
                        if args:
                            m.main()
                        else:
                            load_script(name)
                    self.assertEqual(exit_status.exception.code, 0)
                    command = execute.call_args.args[1]
                    self.assertIn(str(home / '.config/docker/daemon.json'), command)
                    self.assertNotIn('/run/docker.sock', command)
                self.assertEqual(os.environ['DOCKER_HOST'], 'unix:///run/user/1000/docker.sock')
                self.assertNotIn('DOCKER_CONTEXT', os.environ)
