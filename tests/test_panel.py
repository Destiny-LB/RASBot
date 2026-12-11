import tempfile
import unittest
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import Mock, call, patch
from engine_fixture import mock_client
from rasbot.core import Store
from rasbot.engines.codex import CodexClient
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
        self.client.context.return_value = messages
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
        self.assertEqual(self.client.context.call_args_list, [call('original'), call('original')])
        self.client.session_context.assert_not_called()
        self.client.open_session.assert_not_called()
        self.client.send_prompt.assert_not_called()

    def test_disconnected_engine_shows_completed_task_archive(self):
        self.store.transition(self.task, 'queued', 'task_succeeded', self.result)
        messages = [{'type': 'idle', 'outcome': 'succeeded'}]
        with patch.dict('rasbot.task_management.sessions.ENGINES', {self.client.engine_id:
                SimpleNamespace(label='Engine', read_archive=lambda root, sid: messages)}):
            self.client.session_info.side_effect = RuntimeError('ACP: Internal error')
            panel = self.service.panel_view(self.task)
            self.assertEqual(panel['messages'], messages)
            self.assertTrue(panel['archived'])
            self.assertFalse(panel['can_send'] or panel['can_interrupt'])
            self.client.send_prompt.assert_not_called()

    def test_refresh_after_reconnect_only_manual_follow_up_resumes(self):
        client = CodexClient(self.store.root)
        transport = client.transport = Mock()
        transport.process.poll.return_value = None
        transport.call.return_value = {'sessionId': 'original'}
        sid = client.open_session(self.store.root)
        client.journal(sid, 'user', {'text': 'initial task'})
        client.journal(sid, 'idle', {'outcome': 'succeeded'})
        self.store.transition(self.task, 'queued', 'task_succeeded',
                              dict(self.result, engine_id=client.engine_id, engine_url=client.url))
        client.active.clear()
        transport.reset_mock()
        service = Service(SimpleNamespace(store=self.store), client)
        history = client.context(sid)
        for _ in range(3):
            panel = service.panel_view(self.task)
            self.assertEqual(panel['messages'], history)
            self.assertTrue(panel['can_send'])
        transport.call.assert_not_called()
        transport.submit.assert_not_called()
        self.assertFalse(client.active)

        def resume(method, params):
            self.assertEqual((method, params['sessionId']), ('session/resume', sid))
            client.journal(sid, 'update', {'sessionUpdate': 'agent_message_chunk',
                           'content': {'type': 'text', 'text': 'model changed'}})
            return {}

        transport.call.side_effect = resume
        transport.submit.return_value = Future()
        service.panel_send(self.task, 'follow up')
        self.assertEqual(transport.call.call_count, 1)
        transport.submit.assert_called_once_with('session/prompt',
            {'sessionId': sid, 'prompt': [{'type': 'text', 'text': 'follow up'}]})
        self.assertEqual([m['type'] for m in client.context(sid)], ['user', 'idle', 'assistant', 'user'])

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
