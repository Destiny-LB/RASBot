import json
import tempfile
import unittest
from rasbot.core import Store
from rasbot.version_management.audit import version_history


class VersionAuditTests(unittest.TestCase):
    def test_lineage_diff_and_adoption_are_independent_of_historical_decision(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            baseline = store.version({'agent_id': 'precision', 'execution_files': {'openskill/guide.md': 'Read docs\nGenerate'}})
            candidate = store.version({'agent_id': 'precision', 'execution_files': {'openskill/guide.md': 'Read docs\nValidate'}}, baseline)
            rows = {v['id']: v for v in version_history(store, {'precision': baseline})}
            self.assertTrue(rows[baseline]['adopted'])
            self.assertNotIn('body', rows[baseline])
            self.assertNotIn('body', rows[candidate])
            self.assertFalse(rows[candidate]['adopted'])
            self.assertEqual(rows[candidate]['parent'], baseline)
            self.assertIn('-Generate', rows[candidate]['file_diffs'][0]['diff'])
            self.assertIn('+Validate', rows[candidate]['file_diffs'][0]['diff'])

    def test_runs_link_both_versions_by_role_without_duplicating_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            base = store.version({'agent_id': 'precision'})
            child = store.version({'agent_id': 'precision'}, base)
            with store.connect() as db:
                for identity, run in [
                    ('a', dict(baseline=base, state='cancelled')),
                    ('b', dict(baseline=base, candidate=child, state='succeeded', trials=[{}], decision={'q': {}})),
                    ('c', dict(baseline=child, state='developing')),
                ]:
                    db.execute('INSERT INTO evolution_runs VALUES(?,?,?)', (identity, json.dumps(run), 'today'))
            rows = {row['id']: row for row in version_history(store, {})}
            self.assertEqual(rows[base]['evaluations'], [
                {'id': 'b', 'role': 'baseline', 'state': 'succeeded'},
                {'id': 'a', 'role': 'baseline', 'state': 'cancelled'}])
            self.assertEqual(rows[child]['evaluations'], [
                {'id': 'c', 'role': 'baseline', 'state': 'developing'},
                {'id': 'b', 'role': 'candidate', 'state': 'succeeded'}])
            self.assertEqual(rows[base]['adoptions'], [])
            with store.connect() as db:
                db.execute("DELETE FROM evolution_runs WHERE id='b'")
            remaining = {row['id']: [r['id'] for r in row['evaluations']] for row in version_history(store, {})}
            self.assertEqual(remaining, {base: ['a'], child: ['c']})

    def test_display_depends_only_on_version_contents(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            for agent in ('precision', 'sdc'):
                with self.subTest(agent=agent):
                    base = store.version({'agent_id': agent})
                    empty = store.version({'agent_id': agent, 'execution_files': {}}, base)
                    child = store.version({'agent_id': agent, 'execution_files': {}}, empty)
                    rows = {r['id']: r for r in version_history(store, {})}
                    self.assertNotIn('file_diffs', rows[base])
                    self.assertTrue(rows[empty]['source_snapshot'])
                    self.assertFalse(rows[child]['source_snapshot'])
                    self.assertEqual(rows[child]['file_diffs'], [])

    def test_frozen_snapshot_is_not_a_source_edit(self):
        with tempfile.TemporaryDirectory() as root:
            store = Store(root)
            original = store.version({'agent_id': 'precision', 'name': 'baseline'})
            files = {'openskill/01_generate_test_rules.md': 'Original Skill'}
            frozen = store.version({'agent_id': 'precision', 'execution_files': files}, original)
            changed = store.version({'agent_id': 'precision', 'name': 'evolved-execution-package', 'execution_files': {
                'openskill/01_generate_test_rules.md': 'Improved Skill', 'scripts/generation/helper.py': 'print(1)'}}, frozen)
            rows = {v['id']: v for v in version_history(store, {'precision': original})}
            self.assertTrue(rows[frozen]['source_snapshot'])
            item = rows[frozen]['file_diffs'][0]
            self.assertEqual(item['status'], 'snapshot')
            self.assertEqual(item['diff'], '')
            self.assertEqual(item['content'], 'Original Skill')
            changes = {f['path']: f for f in rows[changed]['file_diffs']}
            self.assertEqual(changes['openskill/01_generate_test_rules.md']['status'], 'modified')
            self.assertIn('+Improved Skill', changes['openskill/01_generate_test_rules.md']['diff'])
            self.assertEqual(changes['scripts/generation/helper.py']['status'], 'added')
