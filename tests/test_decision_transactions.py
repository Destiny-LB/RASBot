import unittest
import sqlite3
import json
from pathlib import Path
from unittest.mock import patch
from rasbot.core import Store
from rasbot.version_management import adoption, evaluation as archive
import test_evolution
from rasbot.source_package import hashes
from rasbot.precision.development.sources import observe


class DecisionTests(unittest.TestCase):
    setUp = test_evolution.EvolutionTests.setUp
    deliver_candidate = test_evolution.EvolutionTests.deliver_candidate

    def frozen_candidate(self):
        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Check archive')
        store = self.evo.store
        candidate = store.version(store.versions.load(run['baseline']), run['baseline'])
        run.update(candidate=candidate, state='native_review')
        return self.evo.save(run)

    def successful_run(self):
        run = self.frozen_candidate()
        run.update(state='succeeded', reason='达标', decision=dict(
            basis='native-dfj-redlines', decision_policy='precision-qeg',
            state='succeeded', g=1, red_lines=[], reason='达标'))
        return self.evo.save(run)

    def test_unwritable_archive_does_not_block_cancel_or_failure(self):
        for state in ('cancelled', 'failed'):
            with self.subTest(state=state):
                run = self.frozen_candidate()
                with patch.object(archive, 'TemporaryDirectory', side_effect=PermissionError('read only')) as write:
                    if state == 'cancelled':
                        self.evo.cancel(run['id'])
                    else:
                        run.update(state=state, reason='engine stopped')
                        self.evo.save(run)
                    stored = self.evo.tick(run['id'])
                    self.assertEqual(stored['state'], state)
                    self.assertIn('read only', stored['archive_error'])
                    self.evo.save(stored, 'late session update')
                    self.assertEqual(write.call_count, 1)
                with self.evo.store.connect() as db:
                    self.assertFalse(adoption.switch_blocker(db, 'precision'))
                self.evo.delete_record(run['id'])

    def test_corrupt_shared_archive_cannot_block_a_second_cancellation(self):
        store = self.evo.store
        first = self.evo.cancel(self.frozen_candidate()['id'])
        with store.connect() as db:
            path, card = archive.read_archive(store.versions, db, first['id'])
        path.chmod(0o644)
        path.write_bytes(b'{}')
        path.chmod(0o444)
        second = self.evo.cancel(self.frozen_candidate()['id'])
        self.assertEqual(second['state'], 'cancelled')
        self.assertIn('校验失败', second['archive_error'])
        self.assertFalse(self.evo.page()['active_agents'])
        self.evo.delete_record(second['id'])
        with store.connect() as db:
            for run in (first, second):
                self.assertEqual(archive.read_archive(store.versions, db, run['id']), (path, card))

    def test_archive_insert_error_preserves_verdict_without_granting_adoption(self):
        store = self.evo.store
        with store.connect() as db:
            db.execute("""CREATE TRIGGER refuse AFTER INSERT ON version_evaluations
                          BEGIN SELECT RAISE(FAIL, 'archive blocked'); END""")
        run = self.successful_run()
        stored = self.evo.get(run['id'])
        self.assertEqual(stored['state'], 'succeeded')
        self.assertEqual(stored['decision']['g'], 1)
        self.assertIn('archive blocked', stored['archive_error'])
        with self.assertRaisesRegex(ValueError, '演进成功'):
            adoption.adopt(self.runtime, 'precision', run['candidate'], run['baseline'], run['id'])
        stored['decision']['g'] = 3
        with self.assertRaises(ValueError):
            self.evo.save(stored)
        with self.assertRaisesRegex(ValueError, '已保留演进记录'):
            self.evo.delete_record(run['id'])
        self.assertTrue(Path(run['root']).is_dir())
        with store.connect() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM version_evaluations').fetchone())
            db.execute('DROP TRIGGER refuse')
        self.evo.delete_record(run['id'])
        self.assertEqual(self.runtime.adopted(), run['baseline'])
        adoption.adopt(self.runtime, 'precision', run['candidate'], run['baseline'], run['id'])

    def test_delete_restores_missing_or_corrupt_scorecard_before_removing_working_copy(self):
        store = self.evo.store
        for damage in ('missing', 'corrupt', 'missing_row'):
            with self.subTest(damage=damage):
                run = self.successful_run()
                with store.connect() as db:
                    path, original = archive.read_archive(store.versions, db, run['id'])
                    if damage == 'missing_row':
                        db.execute('DELETE FROM version_evaluations WHERE run_id=?', (run['id'],))
                path.chmod(0o644)
                if damage == 'corrupt':
                    path.write_bytes(b'{}')
                    path.chmod(0o444)
                else:
                    path.unlink()
                with patch.object(Path, 'replace', side_effect=PermissionError('busy')):
                    with self.assertRaisesRegex(ValueError, '已保留演进记录.*busy'):
                        self.evo.delete_record(run['id'])
                self.assertEqual(self.evo.get(run['id'])['decision'], original)
                self.assertTrue(Path(run['root']).is_dir())
                self.evo.delete_record(run['id'])
                with store.connect() as db:
                    self.assertEqual(archive.read_archive(store.versions, db, run['id']), (path, original))
                    archive.require_qualification(store.versions, db, 'precision', run['candidate'], run['id'])
                self.assertFalse(path.stat().st_mode & 0o222)
                self.assertFalse(Path(run['root']).exists())

    def test_delete_rejects_conflicting_archive_or_changed_result(self):
        run = self.successful_run()
        store = self.evo.store
        with store.connect() as db:
            path, card = archive.read_archive(store.versions, db, run['id'])
            db.execute("UPDATE version_evaluations SET evaluator_id='other'")
        with self.assertRaisesRegex(ValueError, '不一致'):
            self.evo.delete_record(run['id'])
        with store.connect() as db:
            db.execute('DELETE FROM version_evaluations')
            db.execute("UPDATE evolution_runs SET body=json_set(body, '$.decision.g', 9)")
        with self.assertRaisesRegex(ValueError, '校验信息'):
            self.evo.delete_record(run['id'])
        self.assertEqual(json.loads(path.read_bytes()), card)
        self.assertTrue(Path(run['root']).is_dir())
        self.assertEqual(self.evo.get(run['id'])['state'], 'succeeded')

    def test_delete_record_preserves_trial_and_current_adopted_version_rollback(self):
        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Check coverage')
        with self.assertRaisesRegex(ValueError, '尚未结束'):
            self.evo.delete_record(run['id'])
        run = self.deliver_candidate(run)
        trial = run['trials'][0]
        task = self.runtime.store.get(trial['task_id'])
        run.update(state='succeeded', decision=dict(basis='native-dfj-redlines', decision_policy='precision-qeg',
                                         state='succeeded', g=1, red_lines=[]))
        self.evo.save(run)
        from rasbot.version_management.adoption import rollback
        self.runtime.store.transition(trial['task_id'], task['state'], 'task_succeeded', task['result'])
        task = self.runtime.store.get(trial['task_id'])
        root = Path(run['root'])
        before = self.evo.get(run['id'])
        self.evo.save(before, 'late session update')
        before['decision']['g'] = 3
        with self.assertRaisesRegex(ValueError, '已归档'):
            self.evo.save(before)
        self.assertEqual(self.evo.get(run['id'])['decision']['g'], 1)
        report = self.runtime.store.root / 'runs' / trial['task_id'] / 'report.md'
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text('keep')
        evidence = report.parent / 'evidence' / 'receipt-original.json'
        evidence.parent.mkdir()
        evidence.write_bytes(b'original')
        self.evo.delete_record(run['id'])
        self.assertEqual(evidence.read_bytes(), b'original')
        self.assertEqual(self.evo.page()['total'], 0)
        kept = self.runtime.store.get(trial['task_id'])
        self.assertEqual((kept['version'], kept['result']), (task['version'], task['result']))
        self.assertEqual(kept['events'], task['events'])
        self.assertFalse(root.exists())
        from rasbot.version_management.audit import version_history
        records = version_history(self.evo.store, {'precision': run['baseline']})
        for record in records:
            if record['id'] in (run['candidate'], run['baseline']):
                self.assertEqual(record['evaluations'][0]['id'], run['id'])
                self.assertTrue(record['evaluations'][0]['archived'])
        from rasbot.version_management.adoption import adopt
        self.assertEqual(self.runtime.adopted(), run['baseline'])
        adopt(self.runtime, 'precision', run['candidate'], run['baseline'], run['id'])
        rollback(self.runtime.store, 'precision', run['candidate'], 1)
        self.assertEqual(self.runtime.adopted(), run['baseline'])
        self.assertFalse(list(root.parent.glob('.deleting-*')))
        self.assertEqual(report.read_text(), 'keep')

    def test_delete_record_recovers_from_busy_workspace_and_interrupted_cleanup(self):
        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Check cleanup')
        self.evo.cancel(run['id'])
        root = Path(run['root'])
        with patch.object(Path, 'rename', side_effect=PermissionError('busy')):
            with self.assertRaisesRegex(ValueError, 'busy'):
                self.evo.delete_record(run['id'])
        self.assertEqual(self.evo.get(run['id'])['state'], 'cancelled')
        staged = root.with_name('.deleting-evolution-' + run['id'] + '-' + 'a'*32)
        root.rename(staged)
        Store(self.runtime.store.root)
        self.assertTrue(root.is_dir())
        with patch('rasbot.core.shutil.rmtree', side_effect=PermissionError('busy')), self.assertLogs('rasbot.core'):
            self.evo.delete_record(run['id'])
        self.assertTrue(list(root.parent.glob('.deleting-*')))
        Store(self.runtime.store.root)
        self.assertFalse(list(root.parent.glob('.deleting-*')))
        self.assertEqual(self.evo.page()['total'], 0)

    def test_commit_failure_rolls_back_adopted_version_and_can_resume(self):
        r = self.deliver_candidate(self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve diagnostic coverage'))
        with self.runtime.store.connect() as c:
            c.execute("CREATE TRIGGER fail_commit BEFORE UPDATE ON evolution_runs WHEN json_extract(NEW.body, '$.state') = 'succeeded' BEGIN SELECT RAISE(ABORT, 'simulated crash'); END")
        r.update(state='succeeded', decision=dict(basis='native-dfj-redlines', decision_policy='precision-qeg',
                                         state='succeeded', g=1, red_lines=[]))
        with self.assertRaises(sqlite3.IntegrityError): self.evo.save(r)
        self.assertEqual(self.evo.get(r['id'])['state'], 'native_cell')
        self.assertNotEqual(self.runtime.adopted('precision'), r['candidate'])
        with self.runtime.store.connect() as c: c.execute('DROP TRIGGER fail_commit')
        self.assertEqual(self.evo.save(r)['state'], 'succeeded')
        self.assertEqual(self.runtime.adopted('precision'), r['baseline'])
        with self.runtime.store.connect() as c:
            self.assertEqual(c.execute('SELECT state FROM version_evaluations').fetchone()[0], 'succeeded')

    def test_scorecard_survives_adopted_version_change_and_reaches_next_development(self):
        from rasbot.evolution import evaluation
        from rasbot.precision.decision import decide

        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve coverage')
        run['candidate'] = self.runtime.store.version(self.runtime.store.versions.load(run['baseline']), run['baseline'])
        with self.runtime.store.connect() as c:
            c.execute('INSERT INTO adopted_versions VALUES(?, ?)', ('precision', 'other-version'))
        scorecard = dict(schema='precision-benchmark', pairs=[dict(slug='holdout', semantic_points=['boundary'])],
                         breakdown={}, q={'baseline': 70, 'candidate': 80}, e=100, g=8,
                         efficiency_reason=None, issues=[], red_lines=[])
        result = evaluation.finish(self.evo, run, verify=None, score=lambda _: scorecard, decide=decide)
        from rasbot.version_management.evaluation import read_archive
        with self.runtime.store.connect() as c:
            card, _ = read_archive(self.runtime.store.versions, c, run['id'])
        self.assertEqual(card.parent, self.runtime.store.versions.root / run['candidate'])
        self.assertFalse(card.stat().st_mode & 0o222)
        self.assertEqual(result['state'], 'succeeded')
        self.assertEqual(self.runtime.adopted('precision'), 'other-version')
        archived = json.loads(card.read_text(encoding='utf8'))
        self.assertEqual(archived, self.evo.get(run['id'])['decision'])
        self.assertEqual({key: archived[key] for key in scorecard}, scorecard)
        self.assertEqual((archived['state'], archived['reason']), (result['state'], result['reason']))
        with self.runtime.store.connect() as c:
            c.execute('DELETE FROM adopted_versions WHERE domain=?', ('precision',))
        next_run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Review independent coverage')
        development = self.evo.tick(next_run['id'])['development']
        entry, = json.loads(Path(development['history_index']).read_text(encoding='utf8'))
        self.assertEqual((entry['run_id'], entry['scorecard_path']), (run['id'], str(card)))

class EvidenceTests(unittest.TestCase):
    def test_initial_candidate_edit_is_in_full_diff(self):
        name = 'scripts/generation/helper.py'
        initial = hashes({name: 'print(2)'})
        dev = {'parent_file_hashes': hashes({name: 'print(1)'}), 'initial_file_hashes': initial}
        result = observe(dev, initial)
        self.assertEqual(result['components'], ['scripts'])
        self.assertEqual(result['development_delta']['paths'], [])
