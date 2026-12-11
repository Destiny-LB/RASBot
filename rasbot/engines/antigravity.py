"""Antigravity CLI (agy) ACP launcher and client."""
import os
from pathlib import Path
import shutil

from .acp_client import AcpClient, AcpEngine
from .acp_transport import Transport
from .executable_file import is_executable_file


def _candidate_paths():
    exe = 'agy.exe' if os.name == 'nt' else 'agy'
    home = Path.home()
    paths = [
        home / '.gemini/bin' / exe,
        home / '.gemini/antigravity-cli/bin' / exe,
        home / '.local/bin' / exe,
    ]
    if os.name == 'nt' and os.environ.get('LOCALAPPDATA'):
        paths.insert(2, Path(os.environ['LOCALAPPDATA']) / 'agy/bin' / exe)
    return paths


def executable():
    override = os.environ.get('RASBOT_ANTIGRAVITY_BIN')
    if override:
        path = Path(override).absolute()
        if not is_executable_file(path):
            raise ValueError('RASBOT_ANTIGRAVITY_BIN 指向的文件不存在或不可执行')
        return [str(path)]
    found = shutil.which('agy.exe' if os.name == 'nt' else 'agy') or shutil.which('agy')
    if found and is_executable_file(Path(found)):
        return [str(Path(found).absolute())]
    for candidate in _candidate_paths():
        if is_executable_file(candidate):
            return [str(candidate.absolute())]
    return None


class AntigravityClient(AcpClient):
    engine_id = 'antigravity'
    requested_mode = 'default'

    def __init__(self, root):
        super().__init__(root, root)

    def start_transport(self):
        command = executable()
        if not command:
            raise RuntimeError('未找到 Antigravity CLI（agy），请先安装或设置 RASBOT_ANTIGRAVITY_BIN')
        return Transport(command + ['acp'], self.notification)


class AntigravityEngine(AcpEngine):
    client_type = AntigravityClient
