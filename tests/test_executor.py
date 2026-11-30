"""Planning shares execution engine sessions, model configuration, and uncertainty handling."""
import unittest
from unittest.mock import patch
import test_agent_runtime
from engine_fixture import mock_client
from rasbot.engine_service import Service

class PlanningTests(unittest.TestCase):
    def setUp(self):
        test_agent_runtime.AgentTests.setUp(self)
        self.client = mock_client()
        self.service = Service(self.runtime, self.client)

    @patch('rasbot.engine_service.validate')
    def test_plan_uses_engine_and_keeps_task_executable(self, validate):
        started = self.service.start(self.task, planning=True)
        self.assertEqual(started['state'], 'engine_running')
        sent = self.client.send_prompt.call_args.args[1]
        self.assertIn('Planning only.', sent)
        self.client.set_model.assert_not_called()
        self.assertEqual(started['result']['agent_manifest']['scope'], 'plan-only')
        self.client.session_context.return_value = [{'type': 'assistant', 'model': {'id': 'configured-model'},
                    'content': [{'type': 'text', 'text': 'Experiment plan'}]}, {'type': 'idle', 'outcome': 'succeeded'}]
        done = self.service.sync(self.task)
        self.assertEqual(done['state'], 'prepared')
        self.assertEqual(done['result']['plan']['text'], 'Experiment plan')
        self.assertEqual(done['result']['plan']['engine_id'], self.client.engine_id)
        self.assertEqual(done['result']['plan']['models'], [{'id': 'configured-model'}])
        self.assertNotIn('session_id', done['result'])
        validate.assert_not_called()
        self.assertEqual(self.service.start(self.task)['result']['agent_manifest']['scope'], 'generate-only')

    def test_uncertain_plan_is_not_replayed(self):
        self.client.send_prompt.side_effect = RuntimeError('response lost')
        result = self.service.start(self.task, planning=True)
        self.assertEqual(result['state'], 'engine_unknown')
        self.assertIn('session_id', result['result'])
        with self.assertRaises(ValueError): self.service.start(self.task, planning=True)
        self.assertEqual(self.client.send_prompt.call_count, 1)
