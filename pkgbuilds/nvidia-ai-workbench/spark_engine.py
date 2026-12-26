"""Keep the desktop, local CLI, backend and setup on one Docker endpoint."""
import json
import os
from pathlib import Path
import stat
import subprocess

MACHINE = Path('/var/lib/omarchy/rootless-docker')
USER_MARKER = '.local/state/omarchy/rootless-docker/enabled'
USER_UNIT = 'nvwb-spark.service'
SYSTEMCTL = '/usr/bin/systemctl'
RUNTIME = '/usr/bin/nvidia-container-runtime'


def native_ready(info, rootless=False):
    host = info.get('hostState', {})
    container = info.get('configuration', {}).get('container', {})
    return all((
        container.get('runtime') == 'docker',
        container.get('buildtime') == 'docker',
        host.get('gitVersion'),
        host.get('gitLFSVersion'),
        host.get('dockerClientVersion'),
        host.get('dockerServerVersion'),
        host.get('dockerIsRunning') is True,
        # Only a verified rootless daemon makes the Ubuntu group check irrelevant.
        rootless or host.get('needDockerGroupAddition') is False,
        host.get('nvidiaRuntimeIsConfigured') is True,
        host.get('containerToolkitVersion'),
        host.get('gpuDevices'),
        host.get('gpuDriverMissing') is False,
    ))


class SetupRequired(SystemExit):
    """The desktop must send this account to the first-run terminal."""


class Engine:
    def __init__(self, home):
        uid = os.geteuid()
        if not uid:
            raise SystemExit('Run Workbench as the desktop user, not root.')
        self.home = home
        self.legacy_unit = f'nvwb-spark@{home.name}.service'
        ready = home / '.nvwb/spark-ready'
        marker = ready.read_text().strip() if ready.is_file() else None
        self.rootless = (home / USER_MARKER).is_file()
        if self.rootless:
            self.host = f'unix:///run/user/{uid}/docker.sock'
            self.unit = USER_UNIT
            self.marker = 'rootless'
        elif marker == '1' and not any((MACHINE / name).exists() for name in ('enabled', 'migration-owner')):
            # Only previously configured machines may keep using the old service.
            self.host = 'unix:///run/docker.sock'
            self.unit = self.legacy_unit
            self.marker = '1'
        else:
            raise SetupRequired('Initialize rootless Docker for this account with omarchy-migrate before Workbench setup.')
        self.configured = marker == self.marker
        for name in ('DOCKER_CONTEXT', 'DOCKER_TLS', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'):
            os.environ.pop(name, None)
        os.environ['DOCKER_HOST'] = self.host

    def info(self):
        endpoint = Path(self.host.removeprefix('unix://'))
        try:
            node = endpoint.lstat()
        except FileNotFoundError:
            raise SystemExit(f'Docker socket missing: {endpoint}. Start the configured Docker service first.')
        if not stat.S_ISSOCK(node.st_mode) or node.st_uid != (os.geteuid() if self.rootless else 0):
            raise SystemExit(f'Unexpected Docker socket or owner at {endpoint}.')
        result = subprocess.run(['/usr/bin/docker', '--host', self.host, 'info', '--format', '{{json .}}'],
                                stdout=subprocess.PIPE, text=True, check=True)
        info = json.loads(result.stdout)
        options = info.get('SecurityOptions')
        if (not info.get('ServerVersion') or not isinstance(options, list) or
                ('name=rootless' in options) != self.rootless):
            raise SystemExit(f'Cannot verify the expected Docker daemon at {self.host}.')
        return info

    def runtime_ready(self, info):
        runtime = info['Runtimes'].get('nvidia')
        if runtime is None:
            return False
        if self.rootless and (runtime.get('path') not in (RUNTIME, 'nvidia-container-runtime') or runtime.get('runtimeArgs')):
            raise SystemExit('Custom NVIDIA runtime detected; inspect the user Docker configuration before setup.')
        return True

    def active(self):
        scope = ['--user'] if self.rootless else []
        return subprocess.run([SYSTEMCTL, *scope, 'is-active', '--quiet', self.unit]).returncode == 0

    def control(self, verb):
        command = [SYSTEMCTL, '--user'] if self.rootless else ['/usr/bin/sudo', '-n', SYSTEMCTL]
        return subprocess.run([*command, verb, self.unit])

    def docker_mount(self):
        # Present the selected daemon's config at the Ubuntu system path too.
        if self.rootless:
            return ['--ro-bind', str(self.home / '.config/docker/daemon.json'), '/etc/docker/daemon.json']
        return []
