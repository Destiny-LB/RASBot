"""Execution-engine registration and lookup for new and archived sessions."""
from dataclasses import dataclass
from typing import Callable
from .antigravity import AntigravityClient, AntigravityEngine, executable as antigravity_executable
from .claude import ClaudeClient, ClaudeEngine, launcher as claude_launcher
from .codex import CodexClient, CodexEngine, launcher as codex_launcher
from .contract import EngineBackend
from .opencode import OpenCodeClient, OpenCodeEngine, executable
from .dsh import DshEngine, DshClient, dsh_launcher


@dataclass(frozen=True)
class EngineSpec:
    label: str
    detect: Callable
    factory: Callable[..., EngineBackend]
    modules: tuple
    preferences_file: str
    read_archive: Callable


DEFAULT_ENGINE = 'dsh'

ENGINES = {
    'dsh': EngineSpec('DSH', dsh_launcher, DshEngine,
                      ('dsh.py','acp_client.py','acp_transport.py','dsh_profile.py','dsh_workspace.py'), 'preferences-dsh.json',
                      lambda root,sid: DshClient(root).context(sid)),
    'opencode': EngineSpec('OpenCode', executable, OpenCodeEngine,
                           ('opencode.py','acp_client.py','acp_transport.py'), 'preferences-opencode.json',
                           lambda root,sid: OpenCodeClient(root).context(sid)),
    'claude': EngineSpec('Claude Code', claude_launcher, ClaudeEngine,
                        ('claude.py','adapter_launcher.py','acp_client.py','acp_transport.py'),
                        'preferences-claude.json', lambda root,sid: ClaudeClient(root).context(sid)),
    'codex': EngineSpec('Codex', codex_launcher, CodexEngine,
                        ('codex.py','adapter_launcher.py','acp_client.py','acp_transport.py'),
                        'preferences-codex.json', lambda root,sid: CodexClient(root).context(sid)),
    'antigravity': EngineSpec('Antigravity', antigravity_executable, AntigravityEngine,
                              ('antigravity.py','acp_client.py','acp_transport.py'),
                              'preferences-antigravity.json', lambda root,sid: AntigravityClient(root).context(sid)),
}


def installed():
    available = []
    for key, spec in ENGINES.items():
        try:
            if spec.detect():
                available.append(key)
        except (ValueError, OSError):
            continue
    return available
