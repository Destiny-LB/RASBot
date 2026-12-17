import json
from pathlib import Path
import tempfile
import unittest

from rasbot.core import Store
from rasbot.version_management import adoption
from rasbot.version_management.audit import version_history
from rasbot.version_management.registry import validate_improvements


class VersionManagementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root)
        self.base = self.store.version({'agent_id': 'precision', 'execution_files': {'guide.md': 'original'}})

    def promote(self, previous, name, parent=None):
        body = {'agent_id': 'precision', 'execution_files': {'guide.md': name}}
        summary = [dict(title=name, before='old', after=name)]
        with self.store.connect() as db:
            version = self.store.versions.register(db, body, parent or previous, goal='Goal', improvements=summary)
        run = dict(id=name, agent_id='precision', candidate=version, baseline=previous,
                   decision=dict(state='promoted', reason=name))
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            self.assertIsNone(adoption.adopt(self.store, db, run, self.base))
        return version

    def test_improvements_keep_only_the_three_summary_fields(self):
        item = dict(title='Change', before='Old', after='New')
        self.assertEqual(validate_improvements([dict(item, extra='unused')]), [item])
        with self.assertRaisesRegex(ValueError, 'improvements'):
            validate_improvements([])
        for field in item:
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, '每项改进'):
                validate_improvements([{**item, field: ' '}])

    def test_only_derived_versions_require_improvements(self):
        root = self.store.versions.root
        candidate = self.promote(self.base, 'first')
        self.assertEqual({p.name for p in (root / self.base).iterdir()}, {'manifest.json', 'source'})
        rows = {row['id']: row for row in version_history(self.store, {})}
        self.assertNotIn('summary', rows[self.base])
        self.assertNotIn('summary_error', rows[self.base])
        self.assertEqual(rows[candidate]['summary']['goal'], 'Goal')
        (root / candidate / 'improvements.json').unlink()
        rows = {row['id']: row for row in version_history(self.store, {})}
        self.assertIn('summary_error', rows[candidate])

    def test_audit_only_shows_events_that_adopted_this_version(self):
        candidate = self.promote(self.base, 'first')
        def history(current):
            return {row['id']: [entry['seq'] for entry in row['adoptions']]
                    for row in version_history(self.store, {'precision': current})}

        self.assertEqual(history(candidate), {self.base: [], candidate: [1]})
        adoption.rollback(self.store, 'precision', candidate, 1)
        self.assertEqual(history(self.base), {self.base: [2], candidate: [1]})

    def test_rollback_follows_adoptions_across_branches_and_restart(self):
        first = self.promote(self.base, 'first')
        second = self.promote(first, 'second', parent=self.base)
        self.store = Store(self.root)
        rows = version_history(self.store, {'precision': second})
        record = next(r for r in rows if r['id'] == second)
        self.assertEqual(record['rollback']['target'], first)
        self.assertEqual(record['summary']['improvements'][0]['title'], 'second')
        self.assertEqual(record['parent'], self.base)
        self.store.create('other', 'op', self.store.version({'agent_id':'other'}))
        self.assertEqual(adoption.rollback(self.store, 'precision', second, 2)['version'], first)
        self.assertEqual(adoption.rollback(self.store, 'precision', first, 1)['version'], self.base)
        again = self.promote(self.base, 'first')
        self.assertEqual(again, first)
        with self.assertRaises(ValueError):
            adoption.rollback(self.store, 'precision', first, 1)
        with self.store.connect() as db:
            self.assertEqual(adoption.scorecard(self.store.versions, db, 2)['reason'], 'second')
            self.assertEqual(adoption.latest_promotion(db, 'precision')['seq'], 5)

    def test_active_agent_blocks_rollback_and_tampered_source_is_rejected(self):
        candidate = self.promote(self.base, 'candidate')
        with self.store.connect() as db:
            db.execute("INSERT INTO evolution_runs VALUES('r', ?, 'now')",
                       (json.dumps(dict(agent_id='precision',state='cancelling')),))
        with self.assertRaisesRegex(ValueError, '演进'):
            adoption.rollback(self.store, 'precision', candidate, 1)
        (self.store.versions.root / candidate / 'source/guide.md').write_text('tampered')
        with self.assertRaisesRegex(ValueError, '校验失败'):
            self.store.versions.load(candidate)

    def test_reopen_preserves_sources_adoption_and_scorecard(self):
        child = self.promote(self.base, 'candidate')
        store = Store(self.root)
        self.assertEqual(store.versions.load(child)['execution_files'], {'guide.md': 'candidate'})
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM version_adoptions').fetchone()[0], 1)
            self.assertEqual(adoption.scorecard(store.versions, db, 1), {'state': 'promoted', 'reason': 'candidate'})
            index = json.loads(db.execute('SELECT body FROM versions WHERE id=?', (child,)).fetchone()[0])
            self.assertNotIn('execution_files', index)
        adoption.rollback(store, 'precision', child, 1)
