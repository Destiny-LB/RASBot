import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from rasbot.core import Store
from rasbot.runtime import Runtime
from rasbot.agent_runtime import bundle, validate


class AgentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.repo = root / 'repo'
        (self.repo / 'tasks/sample').mkdir(parents=True)
        (self.repo / 'prompts').mkdir()
        (self.repo / 'prompts/sample.md').write_text('Original task facts', encoding='utf-8')
        self.runtime = Runtime(Store(root / 'state'), self.repo)
        self.prepared_version = self.runtime.store.version({
            'agent_id': 'precision', 'instructions': 'Plan the precision task.',
            'execution_files': {'openskill/01_generate_test_rules.md': 'Pinned skill'},
        })
        self.task = self.runtime.store.create('precision', 'sample', self.prepared_version)
        run = self.runtime.store.root / 'runs' / self.task
        self.ws = run / 'workspace'
        self.ws.mkdir(parents=True)
        (self.ws / '01_generate/src').mkdir(parents=True)
        (self.ws / '01_generate/src/kernel.cpp').write_text('original')
        self.runtime.store.transition(self.task, 'queued', 'prepared', {'workspace': str(self.ws)})

    def test_bundle_requires_versioned_sources(self):
        store = self.runtime.store
        version = store.version({'agent_id': 'precision'})
        task = store.create('precision', 'sample', version)
        workspace = store.root / 'runs' / task / 'workspace'
        workspace.mkdir(parents=True)
        store.transition(task, 'queued', 'prepared', {'workspace': str(workspace)})
        with self.assertRaisesRegex(ValueError, 'execution_files'):
            bundle(self.runtime, task)

    def test_bundle_exposes_task_assets_without_injecting_operator_prompt(self):
        m = bundle(self.runtime, self.task)
        text = Path(m['instruction']).read_text(encoding='utf-8')
        self.assertNotIn('Original task facts', text)
        self.assertEqual((Path(m['execution_root'])/'prompts/sample.md').read_text(), 'Original task facts')
        self.assertIn('Pinned skill', text)
        self.assertIn('Do NOT execute Step 2/3', text)
        self.assertEqual(self.runtime.store.get(self.task)['state'], 'prepared')
        self.assertNotIn('engine', m)
        self.assertNotIn('transport', m)

    def test_false_success_cannot_pass_gate(self):
        m = bundle(self.runtime, self.task)
        self.assertFalse(validate(self.runtime, m)['passed'])

    def test_protected_asset_change_fails(self):
        m = bundle(self.runtime, self.task)
        (self.ws / '01_generate/src/kernel.cpp').write_text('modified')
        self.assertEqual(validate(self.runtime, m)['reason'], 'Protected task assets changed')

    def test_formal_gate_rejects_smoke_suite(self):
        (self.ws / '02_atk_run').mkdir()
        (self.ws / '02_atk_run/atk_run_config.json').write_text('{"max_cases": 1000}')
        submission = self.ws / '01_generate/submission'
        submission.mkdir()
        (submission / 'test_suite.json').write_text('[{"id": 0}]')
        m = bundle(self.runtime, self.task)
        result = validate(self.runtime, m)
        self.assertFalse(result['passed'])
        self.assertEqual(result['actual'], 1)
        self.assertEqual(result['expected'], 1000)

    def test_duplicate_inputs_still_require_deliverables(self):
        (self.ws / '02_atk_run').mkdir()
        (self.ws / '02_atk_run/atk_run_config.json').write_text('{"max_cases": 2}')
        folder = self.ws / '01_generate/submission'; folder.mkdir()
        (folder / 'test_suite.json').write_text(json.dumps([
            {'id': 0, 'inputs': [{'shape': [16]}]}, {'id': 1, 'inputs': [{'shape': [16]}]}]))
        result = validate(self.runtime, bundle(self.runtime, self.task))
        self.assertEqual(result['reason'], 'Required Step 1 deliverables missing')

    def test_validation_requires_fresh_atk_output(self):
        atk = self.ws / '02_atk_run'
        (atk / 'atk_input').mkdir(parents=True)
        (atk / 'atk_run_config.json').write_text('{"max_cases": 1}')
        submission = self.ws / '01_generate/submission'
        submission.mkdir()
        (submission / 'test_suite.json').write_text(json.dumps([{'id': 1, 'inputs': {'shape': [1]}}]))
        report = self.ws / '01_generate/report'
        report.mkdir()
        for name in ('constraints.md', 'test_rule_design.md', 'trigger_coverage.json', 'trigger_library.md'):
            (report / name).write_text('valid')
        output = atk / 'atk_input/test_suite.atk.json'
        output.write_text('old output')
        manifest = bundle(self.runtime, self.task)

        for returncode, message, create, expected in (
            (0, '', False, False),
            (1, '', True, False),
            (0, 'WARNING: problem', True, False),
            (0, "WARNING: library.source_path should be 'docs/trigger_library.md'", True, True),
            (0, '', True, True),
        ):
            with self.subTest(returncode=returncode, message=message, create=create):
                def prepare(args, **kwargs):
                    fresh = Path(args[args.index('-o') + 1])
                    self.assertNotEqual(fresh, output)
                    self.assertFalse(fresh.exists())
                    if create:
                        fresh.write_text('[{}]')
                    return subprocess.CompletedProcess(args, returncode, stdout=message, stderr='')
                with patch('rasbot.agent_runtime.subprocess.run', side_effect=prepare):
                    result = validate(self.runtime, manifest)
                self.assertEqual(result['passed'], expected)
                self.assertEqual(output.read_text(), '[{}]' if expected else 'old output')
                self.assertEqual(result['atk_input_sha256'],
                    hashlib.sha256(b'[{}]').hexdigest() if expected else None)
                self.assertEqual(list(output.parent.glob('.rasbot-validation-*')), [])

        with patch('rasbot.agent_runtime.subprocess.run', side_effect=subprocess.TimeoutExpired('prepare', 180)):
            with self.assertRaises(subprocess.TimeoutExpired):
                validate(self.runtime, manifest)
        self.assertEqual(output.read_text(), '[{}]')
        self.assertEqual(list(output.parent.glob('.rasbot-validation-*')), [])
