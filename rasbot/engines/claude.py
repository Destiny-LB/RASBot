"""RASBot adapter for Claude over ACP."""
from .acp_client import AcpClient, AcpEngine
from .acp_transport import Transport
from .adapter_launcher import adapter_command


def launcher():
    return adapter_command('claude-agent-acp', 'RASBOT_CLAUDE_ACP_BIN')


class ClaudeClient(AcpClient):
    engine_id = 'claude'
    requested_mode = 'default'

    def __init__(self, root):
        super().__init__(root, root)

    def start_transport(self):
        return Transport(launcher(), self.notification)


class ClaudeEngine(AcpEngine):
    client_type = ClaudeClient
