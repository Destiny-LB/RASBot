"""Execution diagnostics must be independent of the Harness generation format."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rasbot.precision.evaluation import protocol
from rasbot.task_management.analysis import analyze_task


class ExecutionDiagnostics(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.workspace = self.root / 'workspace' / 'op'
        self.workspace.mkdir(parents=True)
        self.task = dict(id='task', domain='precision', state='task_succeeded', slug='op',
                         workflow_state='task_succeeded', version='baseline', events=[],
                         result=dict(workspace=str(self.workspace), delivery_status='verified',
                                     jobs=['j'], task_timing={'elapsed': 10}))

    def test_collection_and_diagnosis_skip_generation_checks(self):
        path = self.workspace / '01_generate/submission/test_suite.json'
        path.parent.mkdir(parents=True)
        path.write_text('[{"id": 1}]')
        trial = {}
        with patch('subprocess.run', side_effect=AssertionError('unexpected script execution')):
            protocol.collect_cell(trial, self.task)
            report = analyze_task(self.task, run_root=self.root)
        self.assertEqual(trial['observed_job_ids'], ['j'])
        self.assertEqual(trial['task_timing'], {'elapsed': 10})
        self.assertIn('trajectory', trial)
        self.assertNotIn('meta_evaluation', trial)
        self.assertTrue({'quality', 'meta_evaluation', 'input_diversity'}.isdisjoint(report))
        self.assertEqual(report['evidence']['hardware_status'], 'workflow_completed')
        self.assertEqual(report['evidence']['generation_integrity']['status'], 'not_recorded')

    def test_archive_integrity_checks_submitted_input_without_generation_artifacts(self):
        folder = self.root / 'evidence'
        folder.mkdir()
        suite = folder / 'executed-suite.json'
        suite.write_bytes(b'{"j": []}')
        manifest = folder / 'manifest.json'
        manifest.write_text(json.dumps(dict(task_id='task', slug='op', version='baseline', status='complete',
                                  files={suite.name: hashlib.sha256(suite.read_bytes()).hexdigest()})))
        self.task['result']['evidence_archive'] = dict(status='complete',
            sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())

        def check():
            return analyze_task(self.task, run_root=self.root)['evidence']['generation_integrity']['status']

        self.assertEqual(check(), 'verified')
        suite.write_bytes(b'[]')
        self.assertEqual(check(), 'invalid')
        suite.write_bytes(b'{"j": []}')
        manifest.write_bytes(b'{}')
        self.assertEqual(check(), 'invalid')
        manifest.unlink()
        self.assertEqual(check(), 'invalid')

    def test_validation_failure_keeps_platform_reason_and_tool_errors(self):
        panel = self.root / 'panel.json'
        panel.write_text(json.dumps([dict(content=[
            dict(type='tool', name='command A', state=dict(kind='execute', status='error')),
            dict(type='tool', name='command B', state=dict(kind='execute', status='failed')),
            dict(type='tool', name='path A', state=dict(kind='read', status='failed')),
            dict(type='tool', name='path B', state=dict(kind='read', status='completed')),
            dict(type='tool', name='unknown tool', state=dict(status='failed')),
            dict(type='tool', state=dict(kind='arbitrary title', status='failed')),
        ])]))
        self.task.update(state='validation_failed', workflow_state='validation_failed',
                         events=[dict(kind='panel.snapshot', payload=dict(artifact=str(panel)))])
        self.task['result']['delivery_reason'] = 'missing report'
        report = analyze_task(self.task, run_root=self.root)
        self.assertEqual(report['diagnosis']['category'], 'validation_failure')
        self.assertEqual(report['diagnosis']['validation_reason'], 'missing report')
        self.assertEqual(report['diagnosis']['tool_failures'], {'execute': 2, 'read': 1, 'other': 2})
        self.assertEqual(report['evidence']['hardware_status'], 'not_evaluated')
