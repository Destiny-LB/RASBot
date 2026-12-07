import tempfile
import unittest
from pathlib import Path
from rasbot.core import Store
from rasbot.agents import DemoAgent
from rasbot.runtime import Runtime
from rasbot.evolution.selection import Selection


class SelectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.runtime = Runtime(Store(root / 'state'), root / 'repo')
        for slug in ('a', 'b'):
            (self.runtime.repo / 'tasks' / slug).mkdir(parents=True)
        (self.runtime.repo / 'prompts').mkdir()
        for slug in ('a', 'b'):
            (self.runtime.repo / 'prompts' / (slug + '.md')).write_text('task')
        repo = self.runtime.repo
        class CatalogFixture(DemoAgent):
            id = 'catalog-fixture'
            evolution = True
            evolution_goal = 'Evaluate diagnosis selection'
            def catalog(self):
                return sorted(p.name for p in (repo / 'tasks').iterdir())
            def eligible(self, slug):
                return (repo / 'prompts' / (slug + '.md')).is_file()
        self.runtime.registry.register(CatalogFixture())
        self.selection = Selection(self.runtime, 'catalog-fixture')

    def task(self, slug, state):
        identity = self.runtime.store.create('catalog-fixture', slug, self.runtime.baseline_for('catalog-fixture'))
        self.runtime.store.transition(identity, 'queued', state, {'session_id': 'real-session'})
        return identity

    def test_defaults_are_first_visible_run_and_independent_operator(self):
        success = self.task('a', 'task_succeeded')
        failure = self.task('a', 'validation_failed')
        newest = self.task('b', 'task_succeeded')
        r = self.selection.recommend()
        self.assertEqual(r['source_ids'], [r['source_choices'][0]['id']])
        self.assertEqual(r['source_ids'], [newest])
        self.assertEqual(r['slugs'], ['b', 'a'])
        self.assertTrue(r['ready'])

    def test_no_evidence_does_not_invent_diagnosis(self):
        r = self.selection.recommend()
        self.assertFalse(r['ready'])
        self.assertEqual(r['source_ids'], [])

    def test_fixed_pool_does_not_silently_expand(self):
        self.selection.pool()
        (self.runtime.repo / 'tasks/new').mkdir()
        (self.runtime.repo / 'prompts/new.md').write_text('new')
        self.assertNotIn('new', self.selection.recommend()['pool'])

    def test_success_only_selects_latest_and_excludes_unstarted_cancel(self):
        self.task('a', 'task_succeeded')
        newest = self.task('b', 'task_succeeded')
        self.task('a', 'cancelled')
        r = self.selection.recommend()
        self.assertEqual(r['source_ids'], [newest])
        self.assertEqual(r['slugs'], ['b', 'a'])

    def test_repeated_load_keeps_same_defaults(self):
        self.task('a', 'task_succeeded')
        first=self.selection.recommend()
        self.assertEqual(first,self.selection.recommend())
        self.assertEqual(len(first['source_ids']),1)
        self.assertEqual(first['slugs'],['a','b'])

    def test_precision_catalog_does_not_require_ssh_session(self):
        precision = Selection(self.runtime)
        self.assertFalse((self.runtime.store.root / 'ssh-session.json').exists())
        result = precision.recommend()
        self.assertEqual(result['policy'], 'completed-run-evidence')
        self.assertEqual(result['pool'], [])
        self.assertFalse(result['benchmark_ready'])
        self.assertNotIn('硬件', result['reason'])
        (self.runtime.repo / 'tasks/aclnnExpm1').mkdir()
        self.assertIn('aclnnExpm1', precision.pool())
        self.assertFalse(precision.path.exists())

    def test_precision_empty_catalog_reports_missing_tasks(self):
        from unittest.mock import patch
        precision = Selection(self.runtime)
        config = dict(fixed={'normal': ['n'], 'known_defect': ['f']})
        with patch.object(precision.agent, 'catalog', return_value=[]), patch(
                'rasbot.precision.benchmark.catalog.load', return_value=config):
            result = precision.recommend()
        self.assertEqual(result['pool'], [])
        self.assertEqual(result['reason'], '固定算子不可用：f、n')
