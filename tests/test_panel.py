import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import call
from engine_fixture import mock_client
from rasbot.core import Store
from rasbot.task_management.sessions import Service


class PanelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(tmp.name)
        self.task = self.store.create('precision', 'sample', self.store.version({'agent_id': 'precision'}))
        self.client = mock_client()
        self.service = Service(SimpleNamespace(store=self.store), self.client)
        self.result = {'session_id': 'original', 'engine_id': self.client.engine_id,
                       'engine_url': self.client.url, 'native_workspace': tmp.name}

    def test_view_only_reads_the_workflows_existing_session(self):
        with self.assertRaisesRegex(ValueError, '尚无'):
            self.service.panel_view(self.task)
        self.store.transition(self.task, 'queued', 'engine_running', self.result)
        messages = [{'type': 'user', 'text': 'original session message'}]
        self.client.session_context.return_value = messages
        for state, interruptible in [('engine_running', True), ('validating', False)]:
            panel = self.service.panel_view(self.task)
            self.assertEqual(panel['session']['id'], 'original')
            self.assertEqual(panel['messages'], messages)
            self.assertEqual((panel['state'], panel['can_send'], panel['can_interrupt']),
                             (state, False, interruptible))
            with self.assertRaises(ValueError):
                self.service.panel_send(self.task, 'duplicate')
            if state == 'engine_running':
                self.store.transition(self.task, state, 'validating', self.result)
        self.assertEqual(self.client.session_info.call_args_list, [call('original'), call('original')])
        self.assertEqual(self.client.session_context.call_args_list, [call('original'), call('original')])
        self.client.open_session.assert_not_called()
        self.client.send_prompt.assert_not_called()

    def test_follow_up_preserves_terminal_state_and_audits_uncertain_submission(self):
        self.store.transition(self.task, 'queued', 'task_succeeded', self.result)
        self.assertTrue(self.service.panel_view(self.task)['can_send'])
        self.assertEqual(self.service.panel_send(self.task, 'inspect report'), {'accepted': True})
        self.client.send_prompt.assert_called_once_with('original', 'inspect report')
        self.client.send_prompt.side_effect = RuntimeError('response lost')
        with self.assertRaisesRegex(RuntimeError, 'response lost'):
            self.service.panel_send(self.task, 'explain result')
        task = self.store.get(self.task)
        self.assertEqual(task['state'], 'task_succeeded')
        self.assertEqual([e['payload']['text'] for e in task['events'] if e['kind'] == 'panel.user_message'],
                         ['inspect report', 'explain result'])
