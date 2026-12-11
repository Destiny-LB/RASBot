"""OpenCode ACP launcher and provider-qualified model identifiers."""
import os
from pathlib import Path
import shutil

from .acp_client import AcpClient, AcpEngine
from .acp_transport import Transport
from .executable_file import is_executable_file


def executable():
    override = os.environ.get('RASBOT_OPENCODE_BIN')
    if override:
        path = Path(override)
    elif os.name == 'nt':
        native = shutil.which('opencode.exe')
        path = (Path(native) if native else
                Path(os.environ.get('APPDATA', '')) / 'npm/node_modules/@opencode/cli/bin/opencode.exe')
    else:
        found = shutil.which('opencode')
        if not found:
            raise ValueError('OpenCode executable not found')
        path = Path(found)
    if not is_executable_file(path):
        raise ValueError('找不到可执行的 OpenCode 文件，请检查 RASBOT_OPENCODE_BIN')
    if path.suffix.lower() in ('.cmd', '.ps1', '.bat', '.js'):
        raise ValueError('Configure the native OpenCode executable, not a script wrapper')
    return [str(path.absolute())]


class OpenCodeClient(AcpClient):
    engine_id = 'opencode'

    def __init__(self, root):
        super().__init__(root, root)

    def start_transport(self):
        return Transport(executable() + ['acp'], self.notification)

    def model_identity(self, value):
        provider, sep, model = value.partition('/')
        if not sep or not provider or not model:
            raise ValueError('OpenCode ACP 模型缺少供应商或模型 ID')
        return {'providerID': provider, 'id': model}

    def model_value(self, model):
        return model['providerID'] + '/' + model['id']


class OpenCodeEngine(AcpEngine):
    client_type = OpenCodeClient
