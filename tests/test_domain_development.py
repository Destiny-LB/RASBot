import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from rasbot.core import Store
from rasbot.evolution.development_workspace import prepare
from rasbot.evolution.runner import Evolution


class DomainDevelopmentTests(unittest.TestCase):
    def test_other_domain_prepares_without_precision_layout(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'store')
            files = {'other/rules.txt': 'baseline'}
            body = {'agent_id': 'other', 'execution_files': files.copy()}
            def prepare_candidate(runtime, source, root, body):
                body['execution_files']['other/rules.txt'] = 'candidate'
                return {'root': str(root), 'status': 'ready'}
            adapter = SimpleNamespace(prepare_development=Mock(side_effect=prepare_candidate), bind_development_parent=Mock())
            runtime = SimpleNamespace(store=store, registry=SimpleNamespace(get=lambda _: adapter))
            evo = Evolution(runtime, None)
            evo.save = lambda run, *args: run
            run = {'id': 'test-evolution', 'baseline': 'selected-baseline', 'root': tmp, 'agent_id': 'other', 'evidence': [{'task_id': 'diagnosis'}]}
            self.assertEqual(prepare(evo, run, body)['state'], 'development_ready')
            adapter.bind_development_parent.assert_called_once_with(run['development'], files)
            self.assertEqual(json.loads(Path(run['development']['baseline_sources']).read_text(encoding='utf8')), files)
            self.assertTrue(Path(run['development']['history_index']).is_file())
            adapter.prepare_development.assert_called_once()
            self.assertFalse((Path(tmp)/'development/execution-package').exists())
