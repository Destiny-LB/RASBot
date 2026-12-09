import unittest
import json
import tempfile
from rasbot.core import Store
from types import SimpleNamespace
from unittest.mock import patch
from rasbot.precision.selection import recommend
from rasbot.precision.evaluation.protocol import validate_selection

class HistorySelectionTests(unittest.TestCase):
    def choices(self, tasks, requested=None):
        agent=SimpleNamespace(id='precision',name='Precision',evolution_goal='goal',title=lambda s:s)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = Store(directory.name)
        version = store.version({'agent_id': 'precision'})
        with store.connect() as db:
            db.executemany('INSERT INTO tasks VALUES(?,?,?,?,?,?,?)',
                           [(t['id'], t['domain'], t['slug'], version, t['state'], json.dumps(t['result']),
                             t['created']) for t in tasks])
        self.version = version
        runtime=SimpleNamespace(repo=None, store=store)
        with patch('rasbot.precision.benchmark.catalog.independent_pool', return_value=['a','b']):
            return recommend(agent,['a','b','n','f'],runtime,requested)
    def task(self, state='task_succeeded', session='sid'):
        return dict(id='run1',domain='precision',slug='a',state=state,created='2026-12-02',version='old',result={'session_id':session})
    def test_selects_run_id_and_preserves_version(self):
        result=self.choices([self.task()])
        self.assertEqual(result['source_ids'],['run1'])
        self.assertEqual(result['source_choices'][0]['version'],self.version)
        self.assertEqual(result['benchmark_fixed'], ['ops-math-v910-aclnnLog1p','ops-nn-v910-aclnnScatterAdd'])
        self.assertEqual(result['slugs'],['b'])
    def test_start_preserves_explicit_choices_and_only_draws_missing_operator(self):
        tasks = [self.task(), dict(self.task(), id='run2', slug='b')]
        with patch('rasbot.precision.selection.choice', side_effect=lambda options: options[0]) as draw:
            choices = self.choices(tasks, dict(source_ids=['run2'], slugs=['a']))
            self.assertEqual((choices['source_ids'], choices['slugs']), (['run2'], ['a']))
            draw.assert_not_called()
            self.assertEqual(self.choices(tasks, dict(source_ids=['run2']))['slugs'], ['a'])
            draw.assert_called_once_with(['a'])

    def test_random_draw_uses_only_remaining_operators(self):
        from rasbot.precision.selection import eligible_after_diagnosis
        sources = [dict(id='s1', slug='a'), dict(id='s2', slug='c')]
        self.assertEqual(eligible_after_diagnosis(['a','b','c','d'], sources, ['s1','s2']), ['b','d'])
        self.assertEqual(eligible_after_diagnosis(['a','c'], sources, ['s1','s2']), [])

    def test_no_execution_or_unfinished_not_offered(self):
        for task in (self.task(session=None),self.task(state='queued'),self.task(state='cancelled')):
            self.assertFalse(self.choices([task])['ready'])
    def test_failure_is_valid_evidence(self):
        self.assertTrue(self.choices([self.task(state='execution_failed')])['ready'])
    def test_empty_sources_rejected(self):
        with self.assertRaises(ValueError):validate_selection(['a','b'],[])
        validate_selection(['a','b'],['run1'])
