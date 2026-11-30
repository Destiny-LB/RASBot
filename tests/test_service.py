from unittest.mock import patch
import unittest
import test_agent_runtime
from rasbot.engine_service import Service


from engine_fixture import mock_client


class ServiceTests(unittest.TestCase):
    def setUp(self):
        test_agent_runtime.AgentTests.setUp(self)
        self.client = mock_client()
        self.service = Service(self.runtime, self.client)

    def test_start_persists_session_and_prevents_duplicate(self):
        task = self.service.start(self.task)
        self.assertEqual(task['state'], 'engine_running')
        self.assertEqual(task['result']['session_id'], 'session-test')
        with self.assertRaises(ValueError): self.service.start(self.task)
        self.assertEqual(self.client.send_prompt.call_count, 1)

    def test_manifest_records_actual_engine_on_disk(self):
        from pathlib import Path
        import json
        self.client.engine_id = 'dsh'
        self.client.transport_name = 'acp'
        task = self.service.start(self.task)
        manifest = task['result']['agent_manifest']
        saved = json.loads((Path(manifest['attempt']) / 'manifest.json').read_bytes())
        self.assertEqual((saved['engine_id'], saved['transport'], saved['engine_url']),
                         ('dsh', 'acp', self.client.url))
        self.assertEqual(saved, manifest)

    def test_unknown_turn_remains_unconfirmed(self):
        self.service.start(self.task)
        self.client.session_context.return_value = [{'type':'idle','outcome':'unknown'}]
        self.assertEqual(self.service.sync(self.task)['state'], 'engine_unknown')

    def test_permission_is_distinct_from_failure(self):
        self.service.start(self.task)
        self.client.permissions_for.return_value = [{'id': 'permission-test'}]
        self.assertEqual(self.service.sync(self.task)['state'], 'waiting_permission')

    def test_model_selected_before_prompt_and_not_changed_on_sync(self):
        import json
        model = {'providerID': 'test', 'id': 'model-a'}
        (self.runtime.store.root / 'preferences.json').write_text(json.dumps({'model': model}))
        task = self.service.start(self.task)
        operations = [item[0] for item in self.client.method_calls]
        self.assertLess(operations.index('set_model'), operations.index('send_prompt'))
        self.assertEqual(task['result']['selected_model'], model)
        (self.runtime.store.root / 'preferences.json').write_text('{"model":null}')
        self.service.sync(self.task)
        self.assertEqual(self.client.set_model.call_count, 1)

    def test_model_failure_does_not_submit_prompt(self):
        (self.runtime.store.root / 'preferences.json').write_text('{"model":{"providerID":"test","id":"missing"}}')
        self.client.set_model.side_effect = RuntimeError('Model unavailable')
        task = self.service.start(self.task)
        self.assertEqual(task['state'], 'engine_unknown')
        self.assertEqual(task['result']['session_id'], 'session-test')
        self.client.send_prompt.assert_not_called()

    def test_stale_session_outcome_does_not_end_active_turn(self):
        self.service.start(self.task)
        self.client.session_context.return_value = [{'type': 'idle', 'outcome': 'interrupted'}, {'type': 'assistant', 'content': []}]
        self.client.session_info.return_value = {'id':'session-test', 'outcome':'interrupted'}
        self.assertEqual(self.service.sync(self.task)['state'], 'engine_running')

    def test_repair_uses_existing_session_and_is_bounded(self):
        task = self.service.start(self.task)
        result = task['result']
        result['validation'] = {'passed': False, 'reason': 'Rule count does not match max_cases'}
        self.runtime.store.transition(self.task, 'engine_running', 'validation_failed', result)
        self.service.repair_generation(self.task)
        repaired = self.runtime.store.get(self.task)
        self.assertEqual(repaired['result']['session_id'], 'session-test')
        self.assertEqual(repaired['result']['repair_attempts'], 1)
        self.assertIn('max_cases', self.client.send_prompt.call_args.args[1])
        result = repaired['result']; result['repair_attempts'] = 3
        self.runtime.store.transition(self.task, 'engine_running', 'validation_failed', result)
        with self.assertRaises(ValueError): self.service.repair_generation(self.task)

    def test_uncertain_submission_preserves_session(self):
        self.client.send_prompt.side_effect = RuntimeError('response lost')
        task = self.service.start(self.task)
        self.assertEqual(task['state'], 'engine_unknown')
        self.assertEqual(task['result']['session_id'], 'session-test')
        self.service.sync(self.task)
        self.assertEqual(self.client.send_prompt.call_count, 1)

    @patch('rasbot.engine_service.validate', return_value={'passed': False})
    def test_successful_agent_still_needs_artifact_validation(self, _):
        self.service.start(self.task)
        self.client.session_context.return_value = [{'type':'idle','outcome':'succeeded'}]
        self.assertEqual(self.service.sync(self.task)['state'], 'validation_failed')
