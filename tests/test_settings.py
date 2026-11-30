import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from rasbot.core import Store
from rasbot.settings import Settings


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        discover = patch("rasbot.settings.installed", return_value=["opencode"])
        discover.start()
        self.addCleanup(discover.stop)
        self.settings = Settings(Store(self.temp.name))
        from engine_fixture import mock_client
        client = mock_client()
        for method in ('client', 'start'):
            mocked = patch('rasbot.engines.opencode.OpenCodeEngine.' + method, return_value=client)
            mocked.start()
            self.addCleanup(mocked.stop)
        client.info = lambda: {'version':'1'}
        client.models = lambda: [{'id':'test'}]
        self.engine = SimpleNamespace(client=client)

    def test_start_probes_installed_engine_once(self):
        self.settings.start(self.engine)
        self.settings.backend("opencode").start.assert_called_once()
