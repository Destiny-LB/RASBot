import json
from pathlib import Path
import tempfile
import unittest

from rasbot.core import Store
from rasbot.runtime import Runtime
from rasbot.version_management import adoption, evaluation
from rasbot.version_management.audit import version_history
from rasbot.version_management.registry import validate_improvements


class VersionManagementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = Store(self.root)
        self.base = self.store.version({'agent_id': 'precision', 'execution_files': {'guide.md': 'original'}})

    def adopt_version(self, previous, name, parent=None):
        body = {'agent_id': 'precision', 'execution_files': {'guide.md': name}}
        summary = [dict(title=name, before='old', after=name)]
        with self.store.connect() as db:
            version = self.store.versions.register(db, body, parent or previous, goal='Goal', improvements=summary)
        run = dict(id=name, agent_id='precision', candidate=version, baseline=parent or previous, state='succeeded',
                   decision=dict(state='succeeded', reason=name))
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM version_evaluations WHERE run_id=?', (name,)).fetchone():
                evaluation.archive_evaluation(self.store.versions, db, run)
        adoption.adopt(Runtime(self.store), 'precision', version, previous, name)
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
        candidate = self.adopt_version(self.base, 'first')
        self.assertEqual({p.name for p in (root / self.base).iterdir()}, {'manifest.json', 'source'})
        rows = {row['id']: row for row in version_history(self.store, {})}
        self.assertNotIn('summary', rows[self.base])
        self.assertNotIn('summary_error', rows[self.base])
        self.assertEqual(rows[candidate]['summary']['goal'], 'Goal')
        (root / candidate / 'improvements.json').unlink()
        rows = {row['id']: row for row in version_history(self.store, {})}
        self.assertIn('summary_error', rows[candidate])

    def test_audit_only_shows_events_that_adopted_this_version(self):
        candidate = self.adopt_version(self.base, 'first')
        def history(current):
            return {row['id']: [entry['seq'] for entry in row['adoptions']]
                    for row in version_history(self.store, {'precision': current})}

        self.assertEqual(history(candidate), {self.base: [], candidate: [1]})
        adoption.rollback(self.store, 'precision', candidate, 1)
        self.assertEqual(history(self.base), {self.base: [2], candidate: [1]})

    def test_rollback_follows_adoptions_across_branches_and_restart(self):
        first = self.adopt_version(self.base, 'first')
        second = self.adopt_version(first, 'second', parent=self.base)
        self.store = Store(self.root)
        rows = version_history(self.store, {'precision': second})
        record = next(r for r in rows if r['id'] == second)
        self.assertEqual(record['rollback']['target'], first)
        self.assertEqual(record['summary']['improvements'][0]['title'], 'second')
        self.assertEqual(record['parent'], self.base)
        self.store.create('other', 'op', self.store.version({'agent_id':'other'}))
        self.assertEqual(adoption.rollback(self.store, 'precision', second, 2)['version'], first)
        self.assertEqual(adoption.rollback(self.store, 'precision', first, 1)['version'], self.base)
        again = self.adopt_version(self.base, 'first')
        self.assertEqual(again, first)
        with self.assertRaises(ValueError):
            adoption.rollback(self.store, 'precision', first, 1)
        with self.store.connect() as db:
            self.assertEqual(evaluation.scorecard(self.store.versions, db, 'second')['reason'], 'second')
            self.assertEqual(adoption.latest_adoption(db, 'precision')['seq'], 5)

    def test_active_agent_blocks_rollback_and_tampered_source_is_rejected(self):
        candidate = self.adopt_version(self.base, 'candidate')
        with self.store.connect() as db:
            db.execute("INSERT INTO evolution_runs VALUES('r', ?, 'now')",
                       (json.dumps(dict(agent_id='precision',state='cancelling')),))
        with self.assertRaisesRegex(ValueError, '演进'):
            adoption.rollback(self.store, 'precision', candidate, 1)
        (self.store.versions.root / candidate / 'source/guide.md').write_text('tampered')
        with self.assertRaisesRegex(ValueError, '校验失败'):
            self.store.versions.load(candidate)

    def test_reopen_preserves_sources_adoption_and_scorecard(self):
        child = self.adopt_version(self.base, 'candidate')
        store = Store(self.root)
        self.assertEqual(store.versions.load(child)['execution_files'], {'guide.md': 'candidate'})
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM version_adoptions').fetchone()[0], 1)
            self.assertEqual(evaluation.scorecard(store.versions, db, 'candidate'), {'state': 'succeeded', 'reason': 'candidate'})
            index = json.loads(db.execute('SELECT body FROM versions WHERE id=?', (child,)).fetchone()[0])
            self.assertNotIn('execution_files', index)
        adoption.rollback(store, 'precision', child, 1)

    def test_only_valid_success_as_candidate_grants_adoption(self):
        runtime = Runtime(self.store)
        candidate = self.store.version(dict(agent_id='precision', execution_files={'guide.md': 'candidate'}), self.base)
        def actions():
            return {row['id']: row.get('adopt') for row in version_history(self.store, {'precision': self.base})}
        def archive(identity, state):
            run = dict(id=identity, agent_id='precision', candidate=candidate, baseline=self.base,
                       state=state, decision=dict(state=state, reason=identity))
            with self.store.connect() as db:
                return evaluation.archive_evaluation(self.store.versions, db, run)
        for state in ('not_qualified', 'inconclusive', 'failed', 'cancelled'):
            archive(state, state)
            with self.assertRaisesRegex(ValueError, '演进成功'):
                adoption.adopt(runtime, 'precision', candidate, self.base, state)
        self.assertIsNone(actions()[candidate])
        self.assertIn(candidate, self.store.versions.baseline_choices({'precision': runtime.registry.get('precision')})['precision'])
        digest = archive('ok', 'succeeded')
        archive('later', 'not_qualified')
        self.assertEqual(actions()[candidate]['run_id'], 'ok')
        self.assertIsNone(actions()[self.base])
        with self.assertRaisesRegex(ValueError, '已变化'):
            adoption.adopt(runtime, 'precision', candidate, 'stale', 'ok')
        with self.assertRaisesRegex(ValueError, '演进成功'):
            adoption.adopt(runtime, 'precision', candidate, self.base, 'later')
        path = self.store.versions.root / candidate / ('scorecard-' + digest + '.json')
        path.chmod(0o644)
        path.write_text('{}')
        self.assertIsNone(actions()[candidate])
        with self.assertRaisesRegex(ValueError, '成绩单校验失败'):
            adoption.adopt(runtime, 'precision', candidate, self.base, 'ok')
        self.assertEqual(runtime.adopted(), self.base)

    def test_switch_transaction_rolls_back_on_write_failure(self):
        import sqlite3
        runtime = Runtime(self.store)
        v = self.adopt_version(self.base, 'first')
        adoption.rollback(self.store, 'precision', v, 1)
        with self.store.connect() as db:
            db.execute("CREATE TRIGGER refuse BEFORE UPDATE ON adopted_versions BEGIN SELECT RAISE(ABORT, 'busy'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            adoption.adopt(runtime, 'precision', v, self.base, 'first')
        with self.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM version_adoptions').fetchone()[0], 2)
        self.assertEqual(runtime.adopted(), self.base)

    def test_picker_uses_cached_validation_but_start_rechecks_source(self):
        from unittest.mock import patch
        adapter = Runtime(self.store).registry.get('precision')
        bad = self.store.version(dict(agent_id='precision', execution_files={'x.py': 'if ?'}), self.base)
        choices = lambda: self.store.versions.baseline_choices({'precision': adapter})['precision']
        self.assertEqual(choices(), [self.base])
        self.assertNotIn(bad, choices())
        with patch.object(self.store.versions, 'executable', wraps=self.store.versions.executable) as check:
            self.assertEqual(choices(), [self.base])
            self.assertNotIn(self.base, [call.args[0] for call in check.call_args_list])
        (self.store.versions.root / self.base / 'source/guide.md').write_text('changed contents')
        self.assertEqual(choices(), [])
        with self.assertRaises(ValueError):
            self.store.versions.executable(self.base, adapter)
