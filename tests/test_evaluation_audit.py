import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from rasbot.core import Store
from rasbot.runtime import Runtime
from rasbot.precision.execution.workflow import PrecisionWorkflows, create_workflow
from rasbot.precision.audit import audit


class AuditTests(unittest.TestCase):
    def test_audit_skips_linked_package_but_includes_regular_package(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'source'
            local = source / 'local'
            local.mkdir(parents=True)
            (local / '__init__.py').touch()
            (local / 'module.py').touch()
            external = root / 'external'
            external.mkdir()
            (external / '__init__.py').touch()
            (external / 'other.py').touch()
            link = source / 'alias'
            if os.name == 'nt':
                import _winapi
                _winapi.CreateJunction(str(external), str(link))
            else:
                link.symlink_to(external, target_is_directory=True)
            with patch('rasbot.__file__', str(source / '__init__.py')):
                report = audit(Store(root / 'data').root, root / 'audit')
            self.assertEqual(set(report['source_sha256']), {'local/__init__.py', 'local/module.py'})
            self.assertFalse((root / 'audit/source/alias').exists())

    def complete_task(self, store, trial=False):
        version = store.version({'name': 'baseline', 'agent_id': 'precision'})
        identity = create_workflow(store, 'precision', 'fixture', version, evolution_trial=trial)
        driver = PrecisionWorkflows(Runtime(store), None)
        ws = store.root / 'runs' / identity / 'workspace' / 'fixture'
        for name, raw in (('01_generate/submission/test_suite.json', '[{"id":1,"inputs":[{"shape":[1]}]}]'),
                          ('02_atk_run/atk_input/test_suite.atk.json', '[]'),
                          ('01_generate/report/trigger_coverage.json', '{"triggers":[]}')):
            path = ws / name
            path.parent.mkdir(parents=True)
            path.write_text(raw)
        panel = ws.parent.parent / 'panel.json'
        panel.write_text('[]')
        with store.connect() as c:
            store.event(c, identity, 'panel.snapshot', {'artifact': str(panel)})
        store.transition(identity, 'queued', 'validating', {})
        driver.complete_native(driver.detail(identity), {
            'workspace': str(ws), 'native_workspace': str(ws.parent),
            'delivery_status': 'verified', 'session_outcome': 'succeeded'
        }, target='task_succeeded')
        return identity, ws

    def test_workflow_inputs_without_recorded_hashes_and_panel_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'data')
            identity, ws = self.complete_task(store)
            before = store.get(identity)
            report = audit(store.root, root / 'audit')
            task, = report['tasks']
            self.assertEqual(task['diagnosis']['context_status'], 'available')
            self.assertEqual(task['input_source'], 'workspace')
            for item in task['integrity'].values():
                self.assertTrue(item['present_in_data_root'])
                self.assertIsNone(item['matches_recorded_hash'])
            artifacts = root / 'audit/artifacts' / identity
            self.assertEqual((artifacts / 'atk_input.json').read_bytes(), b'[]')
            self.assertEqual((artifacts / 'trigger_coverage.json').read_bytes(),
                             (ws / '01_generate/report/trigger_coverage.json').read_bytes())
            self.assertIn('未记录摘要', (root / 'audit/report.md').read_text(encoding='utf8'))
            self.assertEqual(store.get(identity), before)
            for module in ('core.py', 'precision/audit.py', 'task_management/service.py', 'evolution/promotion.py'):
                self.assertIn(module, report['source_sha256'])
                self.assertTrue((root / 'audit/source' / module).is_file())
            with self.assertRaises(FileExistsError):
                audit(store.root, root / 'audit')
            (ws / '02_atk_run/atk_input/test_suite.atk.json').unlink()
            partial = audit(store.root, root / 'partial')['tasks'][0]['integrity']
            self.assertFalse(partial['atk_input']['present_in_data_root'])
            self.assertTrue(partial['suite']['present_in_data_root'])

    def test_audit_uses_task_evidence_without_evolution_record_and_detects_tampering(self):
        from rasbot.evolution.runner import Evolution
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Store(root / 'data')
            identity, ws = self.complete_task(store, trial=True)
            suite = ws / '01_generate/submission/test_suite.json'
            executed = ws.parent.parent / 'evidence/executed-suite.json'
            executed.parent.mkdir()
            executed.write_bytes(b'[{"id":1}]')
            manifest = executed.parent / "manifest.json"
            task = store.get(identity)
            manifest.write_text(json.dumps(dict(task_id=identity, version=task["version"], slug=task["slug"],
                                      status="complete", protected={}, suite_sha256=hashlib.sha256(suite.read_bytes()).hexdigest(),
                                      files={executed.name: hashlib.sha256(executed.read_bytes()).hexdigest()})))
            task["result"]["evidence_archive"] = dict(status="complete", sha256=hashlib.sha256(manifest.read_bytes()).hexdigest())
            with store.connect() as c:
                c.execute("UPDATE tasks SET result=? WHERE id=?", (json.dumps(task["result"]), identity))
            decision = {'state': 'rejected', 'promotion_policy': 'precision-qeg'}
            run = {'id': 'evolution-task', 'state': 'rejected', 'decision': decision,
                   'trials': []}
            Evolution(Runtime(store), None)
            with store.connect() as c:
                c.execute('INSERT INTO evolution_runs VALUES(?,?,?)', ('evolution-task', json.dumps(run), 'now'))
            suite.write_bytes(b'[]')
            report = audit(store.root, root / 'audit')
            task, = report['tasks']
            self.assertEqual(report['evolution'][0]['decision'], decision)
            self.assertEqual(task['input_source'], 'task_evidence')
            self.assertEqual(task['evidence']['generation_integrity']['status'], 'invalid')
            self.assertFalse(task['integrity']['suite']['matches_recorded_hash'])
            self.assertTrue(task['integrity']['atk_input']['matches_recorded_hash'])
            artifacts = root / 'audit/artifacts' / identity
            self.assertEqual((artifacts / 'atk_input.json').read_bytes(), executed.read_bytes())
            self.assertEqual((artifacts / 'suite.json').read_bytes(), suite.read_bytes())

            manifest.write_bytes(b"{}")
            invalid = audit(store.root, root / 'invalid')['tasks'][0]['integrity']
            self.assertFalse(invalid['atk_input']['matches_recorded_hash'])
            self.assertFalse((root / 'invalid/artifacts' / identity / 'atk_input.json').exists())
