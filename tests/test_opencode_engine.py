from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from rasbot.engines.opencode import OpenCodeEngine


class OpenCodeAcpTests(unittest.TestCase):
    def test_launch_command_and_instance_reuse(self):
        with TemporaryDirectory() as tmp:
            engine = OpenCodeEngine(Path(tmp))
            with patch('rasbot.engines.opencode.executable', return_value=['opencode']), patch(
                    'rasbot.engines.opencode.Transport') as launch:
                launch.return_value.process.poll.return_value = None
                client = engine.start()
                self.assertIs(engine.start(), client)
                launch.assert_called_once_with(['opencode', 'acp'], client.notification)
                self.assertEqual(client.transport_name, 'acp')
                self.assertEqual(OpenCodeEngine(Path(tmp)).client().url, client.url)
                engine.stop()
                launch.return_value.close.assert_called_once()

    def test_model_catalog_and_set_round_trip(self):
        with TemporaryDirectory() as tmp:
            client = OpenCodeEngine(Path(tmp)).client()
            client.transport = Mock()
            client.transport.process.poll.return_value = None
            client.transport.call.return_value = {
                'sessionId':'s', 'configOptions':[{'id':'model', 'currentValue':'p/a/b',
                    'options':[{'value':'p/a/b','name':'A','settings':{'secret':'private'}}]}]}
            sid = client.open_session(tmp, 'test')
            self.assertEqual(client.models(), [{'providerID':'p','id':'a/b','name':'A'}])
            self.assertEqual(client.current_model(), {'providerID':'p','id':'a/b'})
            client.set_model(sid, client.current_model())
            client.transport.call.assert_called_with('session/set_config_option',
                {'sessionId':'s','configId':'model','value':'p/a/b'})
