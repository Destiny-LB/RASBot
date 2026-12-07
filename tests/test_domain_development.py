import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from rasbot.core import Store
from rasbot.evolution.development_workspace import prepare
from rasbot.evolution.runner import Evolution
from rasbot.precision.development.sources import observe
from rasbot.evolution.experience import features, diagnostic
from rasbot.source_package import hashes


class DomainDevelopmentTests(unittest.TestCase):
    def test_other_domain_prepares_without_precision_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            adapter = SimpleNamespace(prepare_development=Mock(return_value={'root': tmp, 'status': 'ready'}), bind_development_parent=Mock())
            store = Store(Path(tmp) / 'store')
            files = {'other/rules.txt': 'baseline'}
            baseline = store.version({'agent_id': 'other', 'execution_files': files})
            runtime = SimpleNamespace(store=store, registry=SimpleNamespace(get=lambda _: adapter))
            evo = Evolution(runtime, None)
            evo.save = lambda run, *args: run
            run = {'id': 'test-evolution', 'baseline': baseline, 'root': tmp, 'agent_id': 'other', 'evidence': [{'task_id': 'diagnosis'}]}
            self.assertEqual(prepare(evo, run, {})['state'], 'development_ready')
            adapter.bind_development_parent.assert_called_once_with(run['development'], files)
            self.assertTrue(Path(run['development']['history_index']).is_file())
            adapter.prepare_development.assert_called_once()
            self.assertFalse((Path(tmp)/'development/execution-package').exists())

    def test_actual_changes_drive_diagnostics(self):
        name = 'scripts/generation/helper.py'
        original = hashes({name: 'pass'})
        dev = {'parent_file_hashes': original, 'initial_file_hashes': original}
        dev['source_changes'] = observe(dev, hashes({name: 'print(1)'}))
        run = {'development': dev, 'state': 'failed'}
        self.assertEqual(features(run)['changed_component'], 'scripts')
        self.assertEqual(diagnostic(run)['source_changes']['paths'], [name])

    def test_diagnostic_filters_absolute_paths_and_logs(self):
        run = {'development': {'asset_changes': {
                'modified': ['02_atk_run/atk_run_config.json', 'C:/secret', '../private'],
            'log': 'private output'}}}
        result = diagnostic(run)
        self.assertEqual(result['asset_changes']['modified'], ['02_atk_run/atk_run_config.json'])
        self.assertNotIn('log', result)
        self.assertEqual(features({'development': {}, 'state': 'failed'})['changed_component'], 'unknown')
