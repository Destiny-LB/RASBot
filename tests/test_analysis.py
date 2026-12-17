import unittest
from rasbot.task_management.analysis import diagnose, analyze_task


class AnalysisTests(unittest.TestCase):
    def test_durations_and_missing_evidence(self):
        task = {'id': 'x', 'domain': 'fixture', 'state': 'execution_failed', 'result': {}, 'events': [
            {'kind': 'state.engine_running', 'created': '2026-01-01T00:00:00+00:00'},
            {'kind': 'state.execution_failed', 'created': '2026-01-01T00:00:12+00:00'}]}
        result = diagnose(task)
        self.assertEqual(result['phase_seconds']['engine_running'], 12)
        self.assertEqual(result['context_status'], 'unavailable')
        self.assertEqual(result['category'], 'execution_failure')
        self.assertEqual(analyze_task(task), {'task_id': 'x', 'agent_id': 'fixture', 'diagnosis': result})

    def test_generic_agent_uses_its_validator_reason(self):
        task = {'id': 'test', 'domain': 'fixture', 'state': 'validation_failed', 'events': [],
                'result': {'validation': {'reason': 'fixture validation failed'}, 'error': 'other error'}}
        self.assertEqual(analyze_task(task)['diagnosis']['validation_reason'], 'fixture validation failed')
