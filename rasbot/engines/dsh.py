"""DeepSeek Harness launcher and ACP profile."""
import os
from pathlib import Path
import shutil

from .acp_client import AcpClient, AcpEngine
from .acp_transport import Transport
from .dsh_profile import model_patch
from .executable_file import is_executable_file


class DshClient(AcpClient):
    engine_id = 'dsh'

    def __init__(self, root):
        self.home = Path(os.environ.get('DSH_HOME') or Path.home()/'.dsh').resolve()
        super().__init__(root, self.home)

    def prepare_execution_directory(self, directory):
        if os.name == 'nt':
            from .dsh_workspace import prepare
            prepare(self.root, Path(directory))

    def start_transport(self):
        launcher = dsh_launcher()
        if not launcher:
            raise RuntimeError('未找到 DSH')
        with model_patch(self.home) as patch:
            command, env = dsh_command(launcher, patch)
            return Transport(command, self.notification, env=env)


def dsh_command(launcher, patch):
    command = [str(launcher), '--profile', 'acp']
    env = dict(os.environ)
    if launcher.name.lower() == 'dsh.cmd' and len(launcher.parents) > 3:
        desktop = launcher.parents[3] / 'DeepSeek Harness.exe'
        script = launcher.parents[2] / 'app.asar/dsh/node_modules/@deepseek-ai/dsh-desktop-host/lib/cli.js'
        if desktop.is_file():
            env['ELECTRON_RUN_AS_NODE'] = '1'
            command = [str(desktop), '--expose-internals', str(script), '--profile', 'acp']
    if patch:
        command.extend(['--patch', str(patch)])
    return command, env


def dsh_launcher():
    override = os.environ.get('RASBOT_DSH_BIN')
    found = override or shutil.which('dsh')
    if found and is_executable_file(Path(found)):
        return Path(found).absolute()
    if os.name == 'nt':
        import winreg
        key = r'Software\Microsoft\Windows\CurrentVersion\Uninstall'
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, key) as root:
                    for i in range(winreg.QueryInfoKey(root)[0]):
                        try:
                            with winreg.OpenKey(root, winreg.EnumKey(root, i)) as app:
                                if winreg.QueryValueEx(app, 'DisplayName')[0] == 'DeepSeek Harness':
                                    location = Path(winreg.QueryValueEx(app, 'InstallLocation')[0])
                                    cli = location / 'resources/runtime/cli/bin/dsh.cmd'
                                    if cli.is_file():
                                        return cli
                        except OSError:
                            continue
            except OSError:
                continue
    return None


class DshEngine(AcpEngine):
    client_type = DshClient
