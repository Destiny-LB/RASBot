"""A transport-independent double for the session operations RASBot consumes."""
from unittest.mock import Mock

from rasbot.engines.contract import SessionClient


def mock_client(url='opencode:test'):
    client = Mock(spec=SessionClient)
    client.engine_id = 'opencode'
    client.transport_name = 'acp'
    client.url = url
    client.info.return_value = {'version': 'test'}
    client.open_session.return_value = 'session-test'
    client.session_info.return_value = {'id': 'session-test'}
    client.send_prompt.return_value = {'data': {'id': 'message'}}
    client.session_context.return_value = []
    client.permissions_for.return_value = []
    client.interrupt_session.return_value = {}
    return client
