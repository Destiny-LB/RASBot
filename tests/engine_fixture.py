"""A transport-independent double for the session operations RASBot consumes."""
from unittest.mock import Mock

from rasbot.engines.contract import SessionClient


def mock_client(url='opencode:test'):
    client = Mock(spec=SessionClient)
    client.engine_id = 'opencode'
    client.url = url
    client.info.return_value = {'version': 'test'}
    client.reasoning_options.return_value = []
    client.open_session.return_value = 'session-test'
    client.session_info.side_effect = lambda sid: {'id': sid}
    client.send_prompt.return_value = None
    client.session_context.return_value = []
    client.context.return_value = []
    client.observe_turn.return_value = ('unknown', [])
    client.interrupt_session.return_value = None
    return client
