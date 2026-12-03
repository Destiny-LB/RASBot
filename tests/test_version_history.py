import tempfile
import unittest
from rasbot.core import Store
from rasbot.evolution.version_history import version_history


class VersionAuditTests(unittest.TestCase):
    def test_lineage_diff_and_adoption_are_independent_of_historical_promotion(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            baseline = store.version({'agent_id': 'precision', 'execution_files': {'openskill/guide.md': 'Read docs\nGenerate'}})
            candidate = store.version({'agent_id': 'precision', 'execution_files': {'openskill/guide.md': 'Read docs\nValidate'}}, baseline)
            runs = [{'id': 'run', 'baseline': baseline, 'candidate': candidate,
                     'state': 'promoted', 'evaluator_id': 'fixed', 'created': 'today',
                     'scores': {'baseline_passes': 1, 'candidate_passes': 2, 'tasks_per_arm': 2},
                     'trials': [{'role': 'candidate', 'task_id': 'test'}]}]
            rows = {v['id']: v for v in version_history(store, {'precision': baseline}, runs)}
            self.assertTrue(rows[baseline]['adopted'])
            self.assertFalse(rows[candidate]['adopted'])
            self.assertEqual(rows[candidate]['parent'], baseline)
            self.assertIn('-Generate', rows[candidate]['file_diffs'][0]['diff'])
            self.assertIn('+Validate', rows[candidate]['file_diffs'][0]['diff'])
            self.assertEqual(rows[candidate]['evaluations'][0]['state'], 'promoted')
            self.assertEqual(rows[baseline]['evaluations'][0]['roles'], ['baseline'])
            self.assertEqual(rows[baseline]['evaluations'][0]['trials'], [])

    def test_display_depends_only_on_version_contents(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            for agent in ('precision', 'sdc'):
                with self.subTest(agent=agent):
                    base = store.version({'agent_id': agent})
                    instructions = store.version({'agent_id': agent, 'agent_instructions': ''}, base)
                    empty = store.version({'agent_id': agent, 'execution_files': {}}, instructions)
                    child = store.version({'agent_id': agent, 'execution_files': {}}, empty)
                    rows = {r['id']: r for r in version_history(store, {}, [])}
                    self.assertNotIn('file_diffs', rows[base])
                    self.assertNotIn('instruction_diff', rows[base])
                    self.assertEqual(rows[instructions]['instruction_diff'], '')
                    self.assertNotIn('file_diffs', rows[instructions])
                    self.assertTrue(rows[empty]['source_snapshot'])
                    self.assertFalse(rows[child]['source_snapshot'])
                    self.assertEqual(rows[child]['file_diffs'], [])
                    self.assertNotIn('instruction_diff', rows[child])

    def test_file_version_rejects_separate_instructions(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            with self.assertRaisesRegex(ValueError, 'agent_instructions'):
                store.version({'agent_id': 'precision', 'execution_files': {}, 'agent_instructions': 'overlay'})

    def test_frozen_snapshot_is_not_a_source_edit(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            original = store.version({'agent_id': 'precision', 'name': 'baseline'})
            files = {'openskill/01_generate_test_rules.md': 'Original Skill'}
            frozen = store.version({'agent_id': 'precision', 'execution_files': files}, original)
            changed = store.version({'agent_id': 'precision', 'name': 'evolved-execution-package', 'execution_files': {
                'openskill/01_generate_test_rules.md': 'Improved Skill', 'scripts/generation/helper.py': 'print(1)'}}, frozen)
            rows = {v['id']: v for v in version_history(store, {'precision': original}, [])}
            self.assertTrue(rows[frozen]['source_snapshot'])
            item = rows[frozen]['file_diffs'][0]
            self.assertEqual(item['status'], 'snapshot')
            self.assertEqual(item['diff'], '')
            self.assertEqual(item['content'], 'Original Skill')
            self.assertNotIn('instruction_diff', rows[changed])
            changes = {f['path']: f for f in rows[changed]['file_diffs']}
            self.assertEqual(changes['openskill/01_generate_test_rules.md']['status'], 'modified')
            self.assertIn('+Improved Skill', changes['openskill/01_generate_test_rules.md']['diff'])
            self.assertEqual(changes['scripts/generation/helper.py']['status'], 'added')
