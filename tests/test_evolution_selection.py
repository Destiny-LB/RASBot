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

    def test_defaults_use_latest_eligible_run_and_are_stable_on_reload(self):
        success = self.task('a', 'task_succeeded')
        failure = self.task('a', 'validation_failed')
        newest = self.task('b', 'task_succeeded')
        self.task('a', 'cancelled')
        r = self.selection.recommend()
        self.assertEqual([task['id'] for task in r['source_choices']], [newest, failure, success])
        self.assertEqual(r['source_ids'], [newest])
        self.assertEqual(r['slugs'], ['b', 'a'])
        self.assertTrue(r['ready'])
        self.assertEqual(self.selection.recommend(), r)

    def test_no_evidence_does_not_invent_diagnosis(self):
        r = self.selection.recommend()
        self.assertFalse(r['ready'])
        self.assertEqual(r['source_ids'], [])

    def test_fixed_pool_does_not_silently_expand(self):
        self.selection.pool()
        (self.runtime.repo / 'tasks/new').mkdir()
        (self.runtime.repo / 'prompts/new.md').write_text('new')
        self.assertNotIn('new', self.selection.recommend()['pool'])

    def test_precision_catalog_does_not_require_ssh_session(self):
        precision = Selection(self.runtime)
        self.assertFalse((self.runtime.store.root / 'ssh-session.json').exists())
        result = precision.recommend()
        self.assertEqual(result['policy'], 'completed-run-evidence')
        self.assertEqual(result['pool'], [])
        self.assertFalse(result['benchmark_ready'])
        self.assertEqual(result['reason'], '固定验证算子不可用：ops-math-v910-aclnnLog1p、ops-nn-v910-aclnnScatterAdd')
        (self.runtime.repo / 'tasks/aclnnExpm1').mkdir()
        self.assertIn('aclnnExpm1', precision.pool())
        self.assertFalse(precision.path.exists())
