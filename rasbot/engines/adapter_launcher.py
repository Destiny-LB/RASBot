"""Find ACP adapters and provision missing adapters for installed engine CLIs."""
import logging
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading

from .executable_file import is_executable_file


# Only these tested packages can be installed by discovery.
PACKAGES = {
    'claude-agent-acp': ('claude', '0.113.0'),
    'codex-acp': ('codex', '2.12.1'),
}
_install_lock = threading.Lock()
logger = logging.getLogger(__name__)


def adapter_root():
    if os.name == 'nt':
        local = os.environ.get('LOCALAPPDATA')
        return Path(local) / 'RASBot' / 'acp' if local else None
    return Path(os.environ.get('XDG_DATA_HOME') or Path.home() / '.local/share') / 'rasbot/acp'


def cli_installed(cli):
    configured = os.environ.get('CODEX_PATH' if cli == 'codex' else 'CLAUDE_CODE_EXECUTABLE')
    if (configured and is_executable_file(Path(configured))) or shutil.which(cli):
        return True
    native = cli + ('.exe' if os.name == 'nt' else '')
    if is_executable_file(Path.home() / '.local/bin' / native):
        return True
    if cli == 'codex' and os.name == 'nt' and os.environ.get('LOCALAPPDATA'):
        bins = Path(os.environ['LOCALAPPDATA']) / 'OpenAI/Codex/bin'
        return any(path.is_file() for path in bins.glob('*/codex.exe'))
    return False


def install_adapter(node, name, version, destination, entry):
    with _install_lock:
        if (destination / entry).is_file():
            return
        npm = shutil.which('npm.cmd' if os.name == 'nt' else 'npm')
        if not npm:
            raise ValueError('自动安装 ACP 适配器需要 npm')
        # Launch npm directly where possible, so a timeout stops the package manager.
        npm_cli = Path(npm).parent / 'node_modules/npm/bin/npm-cli.js'
        command = [node, str(npm_cli)] if npm_cli.is_file() else [npm]
        flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        if subprocess.run([node, '-e', "process.exit(Number(process.versions.node.split('.')[0]) >= 22 ? 0 : 1)"],
                          creationflags=flags, timeout=10).returncode:
            raise ValueError('自动安装 ACP 适配器需要 Node.js 22 或更高版本')
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix='.install-') as tmp:
            stage = Path(tmp) / 'package'
            stage.mkdir()
            logger.info('正在安装 ACP 适配器 %s@%s', name, version)
            subprocess.run([*command, 'install', '--prefix', '.', '--no-audit', '--no-fund',
                            '--no-save', '--package-lock=false', f'@agentclientprotocol/{name}@{version}'],
                           cwd=stage, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=flags, timeout=300, check=True)
            if not (stage / entry).is_file():
                raise ValueError('npm 安装完成后未找到适配器入口')
            try:
                stage.rename(destination)
            except OSError:
                # Another RASBot process may have published the same version first.
                if not (destination / entry).is_file():
                    raise


def adapter_command(name, override):
    path = os.environ.get(override)
    if path:
        binary = Path(path)
        if not binary.is_file():
            raise ValueError(f'{override} 指向的文件不存在')
        if binary.suffix.lower() in ('.js', '.mjs', '.cjs'):
            node = shutil.which('node')
            if not node:
                raise ValueError('找不到 Node.js')
            return [node, str(binary.resolve())]
        if binary.suffix.lower() in ('.cmd', '.ps1', '.bat'):
            raise ValueError(f'{override} 需要原生可执行文件或 JavaScript 入口')
        if not is_executable_file(binary):
            raise ValueError(f'{override} 指向的文件不可执行')
        return [str(binary.resolve())]

    binary = shutil.which(name + '.exe' if os.name == 'nt' else name)
    if binary:
        return [binary]

    node = shutil.which('node')
    root = adapter_root()
    entry = Path('node_modules') / '@agentclientprotocol' / name / 'dist/index.js'
    if os.name == 'nt':
        shim = shutil.which(name + '.cmd')
        if shim and node and (Path(shim).parent / entry).is_file():
            return [node, str(Path(shim).parent / entry)]
    if not root or not node:
        raise ValueError(f'未找到 {name} 或 Node.js')
    if (root / entry).is_file():
        return [node, str(root / entry)]

    cli, version = PACKAGES[name]
    destination = root / f'{name}-{version}'
    if not (destination / entry).is_file():
        if not cli_installed(cli):
            raise ValueError(f'未找到 {cli} 或 {name}')
        try:
            install_adapter(node, name, version, destination, entry)
        except (OSError, subprocess.SubprocessError, ValueError) as error:
            logger.warning('自动安装 %s 失败：%s', name, error)
            raise ValueError(f'自动安装 {name} 失败') from error
    return [node, str(destination / entry)]
