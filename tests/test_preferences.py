from rasbot.engines.opencode import OpenCodeClient
import tempfile
import unittest
from unittest.mock import Mock
from rasbot.core import Store
from rasbot.engines.models import apply_model, evolution_model, save_model, model_selection


class PreferencesTests(unittest.TestCase):
    def test_model_specific_effort_is_probed_saved_and_applied_to_new_sessions(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            client = OpenCodeClient(store.root)
            client.require_connection = Mock()
            client.transport = Mock()
            client.model_options = {'currentValue':'p/a', 'options':[{'value':'p/a'}, {'value':'p/b'}]}
            client.efforts_by_model['p/a'] = []
            model = {'id':'b', 'providerID':'p'}
            effort = {'id':'native-effort', 'category':'thought_level', 'type':'select',
                      'options':[{'value':'high', 'name':'High'}], 'currentValue':'high'}
            def reply(method, params):
                if method == 'session/new':
                    return {'sessionId':'session', 'configOptions':[{'id':'model', **client.model_options}]}
                if method == 'session/set_config_option':
                    return {'configOptions':[effort]}
                return {}
            client.transport.call.side_effect = reply
            self.assertEqual(client.reasoning_options(None), [])
            self.assertEqual(client.reasoning_options(model), [{'value':'high', 'name':'High'}])
            self.assertFalse(client.active)
            save_model(store, client, model, 'high')
            with self.assertRaisesRegex(ValueError, '不支持'):
                save_model(store, client, None, 'high')
            sid = client.open_session(directory)
            applied = apply_model(Store(directory), client, sid)
            self.assertEqual(applied, {**model, 'reasoning_effort':'high'})
            self.assertEqual(evolution_model(store, client), applied)
            client.transport.call.assert_called_with('session/set_config_option',
                {'sessionId':sid, 'configId':'native-effort', 'value':'high'})
            effort['currentValue'] = 'low'
            with self.assertRaisesRegex(ValueError, '未确认'):
                client.set_model(sid, applied)
            save_model(store, client, model)
            self.assertEqual(evolution_model(store, client), model)

    def test_catalog_redacts_settings_and_rejects_invalid_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            client = OpenCodeClient(store.root)
            client.require_connection = Mock()
            client.model_options = {'id':'model','currentValue':'p/a','options':[
                {'value':'p/a', 'name':'A', 'settings':{'apiKey':'must-not-leak'}}]}
            self.assertEqual(client.models(), [{'id': 'a', 'providerID': 'p', 'name': 'A'}])
            choice = {'id': 'a', 'providerID': 'p'}
            save_model(store, client, choice)
            self.assertEqual(model_selection(Store(directory), client.engine_id), choice)
            self.assertIsNone(model_selection(store, 'dsh'))
            self.assertIsNone(model_selection(store, ''))
            with self.assertRaises(ValueError):
                save_model(store, client, {'id': 'missing', 'providerID': 'p'})
            self.assertEqual(model_selection(store, client.engine_id), choice)
            save_model(store, client, None)
            self.assertIsNone(model_selection(store, client.engine_id))


class EvolutionModelTests(unittest.TestCase):
    def resolve(self, selected, available=True, requested=None):
        from rasbot.engines.models import evolution_model
        with tempfile.TemporaryDirectory() as directory:
            store = Store(directory)
            client = OpenCodeClient(store.root)
            client.require_connection = Mock()
            client.model_options = {'id':'model', 'currentValue':selected,
                                    'options':[{'value':'p/m'}] if available else []}
            return evolution_model(store, client, requested)

    def test_follow_opencode(self):
        self.assertEqual(self.resolve('p/m'), {'providerID':'p','id':'m'})

    def test_explicit_model_has_priority(self):
        self.assertEqual(self.resolve([], requested={'providerID': 'explicit', 'id': 'chosen'}), {'providerID': 'explicit', 'id': 'chosen'})

    def test_missing_model_is_not_guessed(self):
        with self.assertRaisesRegex(ValueError, '无法确定'):
            self.resolve(None)

    def test_unavailable_current_model_is_rejected(self):
        with self.assertRaisesRegex(ValueError, '不可用'):
            self.resolve('p/m', available=False)

    def test_connection_failure_is_chinese(self):
        from rasbot.engines.models import evolution_model
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as directory:
            client = OpenCodeClient(Store(directory).root)
            with self.assertRaisesRegex(ValueError, '无法读取'):
                evolution_model(Store(directory),client)
