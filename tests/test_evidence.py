import hashlib
import tempfile
import unittest
from pathlib import Path
from rasbot.precision.execution.evidence import generation_integrity
from rasbot.task_management.analysis import analyze_task
from rasbot.precision.agent import PrecisionAgent


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.suite = self.root / '01_generate/submission/test_suite.json'
        self.atk = self.root / '02_atk_run/atk_input/test_suite.atk.json'
        for path in (self.suite, self.atk):
            path.parent.mkdir(parents=True); path.write_bytes(b'[]')
        digest = hashlib.sha256(b'[]').hexdigest()
        self.task = {'id': 'test', 'domain': 'precision', 'state': 'task_succeeded', 'events': [],
                     'result': {'workspace': str(self.root), 'validation': {
                         'passed': True, 'suite_sha256': digest, 'atk_input_sha256': digest}}}

    def test_hashes_verified_for_current_task_only(self):
        self.assertTrue(generation_integrity(self.task['result'])['verified'])

    def test_tampering_invalidates_comparison_even_after_generation_pass(self):
        self.suite.write_bytes(b'[1]')
        verdict = PrecisionAgent(self.root).evaluate(self.task)
        self.assertFalse(verdict['passed']); self.assertFalse(verdict['comparable'])
        self.assertEqual(verdict['artifact_integrity']['status'], 'invalid')

    def test_missing_file_is_not_zero_failures(self):
        self.atk.unlink()
        self.assertEqual(generation_integrity(self.task['result'])['status'], 'invalid')

    def test_no_digest_is_not_verified(self):
        self.assertEqual(generation_integrity({'validation': {'passed': True}})['status'], 'not_recorded')

    def test_verified_workflow_completion_is_visible_in_analysis(self):
        from rasbot.precision.execution.evidence import task_evidence
        self.task['workflow_state'] = 'task_succeeded'
        self.assertEqual(task_evidence(self.task)['hardware_status'], 'not_evaluated')
        self.task['result']['delivery_status'] = 'verified'
        self.assertEqual(task_evidence(self.task)['hardware_status'], 'workflow_completed')

    def test_report_claims_do_not_create_hardware_success(self):
        self.task['result']['validation']['hardware_executed'] = True
        r = analyze_task(self.task)
        self.assertEqual(r['evidence']['hardware_status'], 'not_evaluated')
        self.assertIsNone(r['evidence']['root_cause_confirmed'])
