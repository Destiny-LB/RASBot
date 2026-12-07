import unittest
from types import SimpleNamespace
from unittest.mock import patch
from rasbot.precision.selection import recommend
from rasbot.precision.evaluation.protocol import validate_selection

class HistorySelectionTests(unittest.TestCase):
    def choices(self, tasks, requested=None):
        agent=SimpleNamespace(id='precision',name='Precision',evolution_goal='goal',title=lambda s:s)
        runtime=SimpleNamespace(store=SimpleNamespace(snapshot=lambda:{'tasks':tasks}))
        data=dict(version='1', tasks=[dict(slug='b')], fixed=dict(normal=['n'],known_defect=['f']))
        with patch('rasbot.precision.benchmark.catalog.load',return_value=data):
            return recommend(agent,['a','b','n','f'],runtime,requested)
    def task(self, state='task_succeeded', session='sid'):
        return dict(id='run1',domain='precision',slug='a',state=state,created='2026-12-02',version='old',result={'session_id':session})
    def test_selects_run_id_and_preserves_version(self):
        result=self.choices([self.task()])
        self.assertEqual(result['source_ids'],['run1'])
        self.assertEqual(result['source_choices'][0]['version'],'old')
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
        from rasbot.precision.selection import sample_independent
        sources = [dict(id='s1', slug='a'), dict(id='s2', slug='c')]
        with patch('rasbot.precision.selection.choice', side_effect=lambda pool: pool[-1]) as draw:
            self.assertEqual(sample_independent(['a','b','c','d'], sources, ['s1','s2']), ['d'])
            draw.assert_called_once_with(['b','d'])
            self.assertEqual(sample_independent(['a','c'], sources, ['s1','s2']), [])
            draw.assert_called_once()

    def test_no_execution_or_unfinished_not_offered(self):
        for task in (self.task(session=None),self.task(state='queued'),self.task(state='cancelled')):
            self.assertFalse(self.choices([task])['ready'])
    def test_failure_is_valid_evidence(self):
        self.assertTrue(self.choices([self.task(state='execution_failed')])['ready'])
    def test_empty_sources_rejected(self):
        with self.assertRaises(ValueError):validate_selection(['a','b'],[])
        validate_selection(['a','b'],['run1'])
