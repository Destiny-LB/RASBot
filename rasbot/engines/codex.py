"""RASBot adapter for Codex over ACP."""
import os
from pathlib import Path

from .acp_client import AcpClient, AcpEngine
from .acp_transport import Transport
from .adapter_launcher import adapter_command


def launcher():
    return adapter_command('codex-acp', 'RASBOT_CODEX_ACP_BIN')


def process_environment():
    env = os.environ.copy()
    if os.name != 'nt' or any(k.lower() in ('http_proxy', 'https_proxy', 'all_proxy') for k in env):
        return env
    # Codex reads proxy variables, while Windows applications also use Internet Settings.
    from urllib.request import getproxies_registry
    proxies = getproxies_registry()
    for scheme in ('http', 'https'):
        if scheme in proxies:
            env[scheme.upper() + '_PROXY'] = proxies[scheme]
    if proxies and 'NO_PROXY' not in os.environ:
        import winreg
        bypass = []
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r'Software\Microsoft\Windows\CurrentVersion\Internet Settings') as key:
                bypass = winreg.QueryValueEx(key, 'ProxyOverride')[0].split(';')
        except OSError:
            pass
        hosts = [host.removeprefix('*.') for host in bypass if host and host != '<local>']
        env['NO_PROXY'] = ','.join(['localhost', '127.0.0.1', '::1', *hosts])
    return env


class CodexClient(AcpClient):
    engine_id = 'codex'

    def __init__(self, root):
        super().__init__(root, root)

    def start_transport(self):
        return Transport(launcher(), self.notification, env=process_environment())

    def release_workspace(self, directory):
        """Release Windows Node REPL helpers left behind after session/close."""
        if os.name != 'nt' or not self.transport or self.transport.process.poll() is not None:
            return
        import psutil

        stopped = []
        try:
            children = psutil.Process(self.transport.process.pid).children(recursive=True)
        except psutil.NoSuchProcess:
            return
        for child in reversed(children):
            try:
                exe = Path(child.exe())
                if exe.name.lower() not in {'node.exe', 'node_repl.exe'} or 'cua_node' not in (
                        part.lower() for part in exe.parts):
                    continue
                cwd = child.cwd()
                if cwd and Path(cwd).resolve().is_relative_to(directory):
                    child.terminate()
                    stopped.append(child)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        if stopped:
            psutil.wait_procs(stopped, timeout=2)


class CodexEngine(AcpEngine):
    client_type = CodexClient
