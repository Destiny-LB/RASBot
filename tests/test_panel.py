import unittest
from engine_fixture import mock_client
import test_agent_runtime
from rasbot.engine_service import Service


class PanelTests(unittest.TestCase):
    def setUp(self):
        test_agent_runtime.AgentTests.setUp(self)
        self.client = mock_client()
        self.service = Service(self.runtime, self.client)

    def test_open_does_not_start_model_and_reuses_session(self):
        first = self.service.panel_open(self.task)
        second = self.service.panel_open(self.task)
        self.assertEqual(first['session']['id'], second['session']['id'])
        self.assertEqual(first['state'], 'panel_ready')
        self.client.open_session.assert_called_once()
        self.client.send_prompt.assert_not_called()

    def test_panel_actions_follow_session_even_when_task_states_share_a_label(self):
        from rasbot.task_states import public_task_record
        panel = public_task_record(self.service.panel_open(self.task))
        self.assertEqual((panel['state'], panel['can_send'], panel['can_interrupt']), ('pending', True, False))
        store = self.runtime.store
        result = store.get(self.task)['result']
        previous = 'panel_ready'
        for internal, interruptible in [('waiting_permission', True), ('engine_unknown', True), ('validating', False)]:
            store.transition(self.task, previous, internal, result)
            panel = public_task_record(self.service.panel_view(self.task))
            self.assertEqual((panel['state'], panel['can_send'], panel['can_interrupt']), ('running', False, interruptible))
            with self.assertRaises(ValueError):
                self.service.panel_send(self.task, 'duplicate')
            previous = internal

    def test_first_message_includes_contract_and_is_audited(self):
        self.service.panel_open(self.task)
        self.service.panel_send(self.task, 'Generate cases')
        sent = self.client.send_prompt.call_args.args[1]
        self.assertIn('TASK_SLUG=sample', sent)
        self.assertNotIn('Original task facts', sent)
        self.assertIn('Generate cases', sent)
        self.assertTrue(any(e['kind']=='panel.user_message' for e in self.runtime.store.get(self.task)['events']))
        with self.assertRaises(ValueError): self.service.panel_send(self.task,'duplicate')

    def test_native_prompt_with_lost_response_is_audited(self):
        self.service.panel_open(self.task)
        store = self.runtime.store
        result = dict(store.get(self.task)['result'], native_workspace='workspace')
        store.transition(self.task, 'panel_ready', 'task_succeeded', result)
        self.client.send_prompt.side_effect = RuntimeError('response lost')
        with self.assertRaisesRegex(RuntimeError, 'response lost'):
            self.service.panel_send(self.task, 'inspect the report')
        self.assertTrue(any(e['kind'] == 'panel.user_message' for e in store.get(self.task)['events']))

    def test_permission_must_belong_to_task_and_not_allow_always(self):
        self.service.panel_open(self.task)
        with self.assertRaises(ValueError): self.service.panel_permission(self.task,'foreign','once')
        with self.assertRaises(ValueError): self.service.panel_permission(self.task,'permission','always')
        self.client.permissions_for.return_value = [{'id': 'permission'}]
        self.service.panel_permission(self.task,'permission','reject')
        self.client.reply_permission.assert_called_once_with('session-test', 'permission', 'reject')
