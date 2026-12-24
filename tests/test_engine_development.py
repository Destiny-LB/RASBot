import json
import unittest
from rasbot.evolution.engine_development import validate_delivery, version_from_hashes
from rasbot.source_package import hashes

class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.report = {'status':'completed', 'review':{'status':'passed','findings':'tested boundary','version':'baseline'}}
    def test_accepts_review_and_matching_version(self):
        self.assertEqual(validate_delivery(json.dumps(self.report), 'baseline'), self.report)
    def test_rejects_wrong_version(self):
        with self.assertRaisesRegex(ValueError,'版本'):
            validate_delivery(json.dumps(self.report), 'candidate')
    def test_requires_review_findings(self):
        del self.report['review']['findings']
        with self.assertRaisesRegex(ValueError, '依据'):
            validate_delivery(json.dumps(self.report), 'baseline')
    def test_blocked_does_not_require_delivery(self):
        with self.assertRaisesRegex(ValueError,'unavailable'):
            validate_delivery(json.dumps({'status':'blocked','findings':'unavailable'}), 'baseline')

class EngineFlowTests(unittest.TestCase):
    def setUp(self):
        import test_evolution
        test_evolution.EvolutionTests.setUp(self)
    def test_one_engine_session_and_no_platform_acceptance(self):
        from unittest.mock import patch
        from pathlib import Path
        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve coverage')
        self.assertEqual(run['state'], 'planned')
        self.assertEqual(run['evidence'][0]['task_id'], self.task)
        self.assertEqual(run['evidence'][0]['version'], self.runtime.store.get(self.task)['version'])
        self.assertEqual(run['policy']['decision_policy'], 'precision-qeg')
        self.assertEqual(run['trials'], [])
        self.evo.save(run)
        run=self.evo.tick(run['id'])
        self.assertEqual(run['state'],'development_ready')
        from rasbot.task_management.states import public_run
        record = public_run(self.evo.get(run['id']))
        self.assertEqual(record['evidence'][0]['state'], 'succeeded')
        self.assertNotIn('evidence', record['development'])
        self.assertNotIn('development_body', record)
        count=self.client.open_session.call_count
        run=self.evo.tick(run['id'])
        self.assertEqual(self.client.open_session.call_count,count+1)
        self.assertIn('原生委派',self.client.send_prompt.call_args.args[1])
        dev=run['development']
        history = Path(dev['history_index'])
        self.assertEqual(json.loads(history.read_text(encoding='utf8')), [])
        self.assertIn(str(history), self.client.send_prompt.call_args.args[1])
        self.assertIn('scorecard_path', self.client.send_prompt.call_args.args[1])
        (Path(dev['package'])/'scripts/generation/helper.py').write_text('print(23)')
        adapter=self.runtime.registry.get('precision')
        version = version_from_hashes(hashes(adapter.collect_development(dev)))
        report={'status':'completed','improvements':[dict(title='Helper',before='Original',after='Print 23')],
                'review':{'status':'passed','findings':'independent review','version':version}}
        self.client.session_context.return_value=[{'type':'assistant','content':[
            {'type':'tool','name':'Task','toolCallId':'child-call','state':{'status':'completed'}},
            {'type':'text','text':json.dumps(report)}]}, {'type':'idle','outcome':'succeeded'}]
        from rasbot.precision.development import sources
        from rasbot.evolution.runner import Evolution
        import sqlite3
        with self.runtime.store.connect() as db:
            db.execute("CREATE TRIGGER fail_registration BEFORE UPDATE ON evolution_runs "
                       "WHEN json_extract(NEW.body, '$.state') = 'evaluating' "
                       "BEGIN SELECT RAISE(ABORT, 'interrupted registration'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.evo.tick(run['id'])
        with self.runtime.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM versions WHERE parent=?',
                                        (run['baseline'],)).fetchone()[0], 0)
            db.execute('DROP TRIGGER fail_registration')
        with (patch.object(sources, 'collect', wraps=sources.collect) as collect,
              patch('rasbot.evolution.engine_development.hashes', wraps=hashes) as hash_sources):
            run = self.evo.tick(run['id'])
            collect.assert_called_once()
            hash_sources.assert_called_once()
        stored = self.evo.get(run['id'])
        self.assertEqual(stored['development']['status'], 'frozen')
        self.assertEqual((stored['state'], stored['candidate'], stored['trials']),
                         ('evaluating', run['candidate'], []))
        # A new controller can dispatch even if the editable copy has since changed.
        (Path(dev['package'])/'scripts/generation/helper.py').write_text('print(99)')
        restarted = Evolution(self.runtime, self.evo.engine)
        with patch.object(restarted, 'save', side_effect=OSError('interrupted enqueue')):
            with self.assertRaises(OSError):
                restarted.tick(run['id'])
        started = restarted.tick(run['id'])
        self.assertEqual(started['state'], 'native_cell')
        self.assertEqual(started['candidate'], run['candidate'])
        with self.runtime.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM task_workflows').fetchone()[0], 1)
        body = self.runtime.store.versions.load(run['candidate'])
        self.assertEqual(body['execution_files']['scripts/generation/helper.py'], 'print(23)')
        self.assertEqual(self.client.open_session.call_count,count+1)

    def test_failed_delivery_returns_to_same_session_then_freezes(self):
        from pathlib import Path
        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve coverage')
        run = self.evo.tick(run['id'])
        run = self.evo.tick(run['id'])
        sid = run['session_id']
        opens = self.client.open_session.call_count
        dev = run['development']
        baseline = Path(dev['baseline_sources'])
        original = baseline.read_bytes()
        baseline.write_text('{}')
        bad = [{'type':'assistant','content':[{'type':'text','text':'bad json'}]},
               {'type':'idle','outcome':'succeeded'}]
        self.client.session_context.return_value = bad
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_feedback_ready')
        self.assertIn('受保护资产', run['development']['delivery_feedback'])
        self.assertNotIn('candidate', run)
        run = self.evo.tick(run['id'])
        self.assertEqual(self.client.open_session.call_count, opens)
        self.assertEqual(self.client.send_prompt.call_args.args[0], sid)
        self.assertIn('必须恢复原样', self.client.send_prompt.call_args.args[1])
        calls = self.client.send_prompt.call_count
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'developing')
        self.assertEqual(self.client.send_prompt.call_count, calls)
        baseline.write_bytes(original)
        (Path(dev['package'])/'scripts/generation/helper.py').write_text('print(29)')
        files = self.runtime.registry.get('precision').collect_development(dev)
        report = {'status':'completed','improvements':[dict(title='Helper',before='Original',after='Print 29')],
                  'review':{'status':'passed','findings':'rechecked','version':version_from_hashes(hashes(files))}}
        self.client.session_context.return_value = bad + [
            {'type':'assistant','content':[{'type':'text','text':json.dumps(report)}]},
            {'type':'idle','outcome':'succeeded'}]
        run = self.evo.tick(run['id'])
        self.assertEqual(run['development']['status'], 'frozen')
        self.assertIn('candidate', run)
        self.assertNotIn('delivery_feedback', run['development'])

    def test_preparation_does_not_hash_historical_artifacts(self):
        from pathlib import Path
        from unittest.mock import patch
        run=self.evo.create([self.task],['holdout'],self.model,evolution_goal='Coverage')
        index_path=Path(run['evidence'][0]['evidence_index'])
        index=json.loads(index_path.read_text(encoding='utf8'))
        artifact=Path(run['root'])/'large-report.log';artifact.write_text('historical data')
        index['artifacts'].append({'path':str(artifact),'kind':'file','status':'available'})
        index_path.write_text(json.dumps(index),encoding='utf8')
        original=Path.read_bytes
        def read(path):
            if path==artifact: raise AssertionError('Historical file hashed during preparation')
            return original(path)
        with patch.object(Path,'read_bytes',read):
            result=self.evo.tick(run['id'])
        protected=result['development']['evidence_hashes']
        self.assertNotIn(str(artifact),protected)
        self.assertIn(str(index_path),protected)
        self.assertIn(index['record'],protected)

    def test_multiple_history_records_are_preserved(self):
        other=self.runtime.store.create('precision','sample',self.runtime.baseline_for('precision'))
        self.runtime.store.transition(other,'queued','execution_failed',{'session_id':'second-run','error':'specific failure'})
        run=self.evo.create([self.task,other],['holdout'],self.model,evolution_goal='Compare failures')
        self.assertEqual([e['task_id'] for e in run['evidence']],[self.task,other])
        from pathlib import Path
        index=json.loads(Path(run['evidence'][1]['evidence_index']).read_text(encoding='utf8'))
        record=json.loads(Path(index['record']).read_text(encoding='utf8'))
        self.assertEqual(record['result']['error'],'specific failure')
        self.assertEqual(run['trials'],[])

    def test_development_history_preserves_outcomes_and_rollback(self):
        from pathlib import Path
        from rasbot.precision.development.sources import changes

        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Coverage')
        base = self.runtime.baseline_for('precision')
        child = self.evo.store.version({'agent_id':'precision','name':'old'}, base)
        rollback = {'time': '2026-01-02', 'version': base}
        scored = dict(schema='precision-benchmark', state='succeeded', reason='ok', pairs=[{'slug': 'historical-operator'}],
                      q={'baseline': 70, 'candidate': 80}, e=103, g=8.6)
        previous = [
            dict(id='adopted', agent_id='precision', state='succeeded', timeline=[],
                 evolution_goal='Track coverage', baseline=base, candidate=child, decision=scored,
                 development={'root': 'prior-development', 'source_changes': {'paths': ['check.py']}}),
            dict(id='failed', agent_id='precision', state='failed', reason='engine unavailable',
                 decision={'schema': 'other-format'}),
            dict(id='pending', agent_id='precision', state='developing'),
            dict(id='other', agent_id='other', state='succeeded'),
        ]
        with self.evo.store.connect() as db:
            from rasbot.version_management.evaluation import archive_evaluation
            archive_evaluation(self.evo.store.versions, db, previous[0])
            db.execute("INSERT INTO version_adoptions(agent_id,previous,version,run_id,created) VALUES('precision',?,?,'adopted','2026-01-01')",(base,child))
            db.execute("INSERT INTO version_adoptions(agent_id,previous,version,run_id,created,reverts) VALUES('precision',?,?,'adopted','2026-01-02',last_insert_rowid())",(child,base))
            db.executemany('INSERT INTO evolution_runs VALUES(?,?,?)',
                           [(p['id'], json.dumps(p), '2026-01-01') for p in previous])
        dev = self.evo.tick(run['id'])['development']
        path = Path(dev['history_index'])
        entries = {p['run_id']: p for p in json.loads(path.read_text(encoding='utf8'))}
        self.assertEqual(set(entries), {'adopted', 'failed'})
        self.assertEqual(entries['adopted']['rollback'], rollback)
        self.assertEqual(entries['adopted']['outcome'], 'succeeded')
        self.assertEqual(entries['adopted']['goal'], 'Track coverage')
        self.assertEqual(entries['adopted']['changed_paths'], ['check.py'])
        self.assertIsNone(entries['failed']['goal'])
        self.assertEqual(entries['failed']['reason'], 'engine unavailable')
        self.assertNotIn('scorecard_path', entries['failed'])
        self.assertNotIn('historical-operator', path.read_text(encoding='utf8'))
        card = Path(entries['adopted']['scorecard_path'])
        self.assertTrue(card.is_absolute())
        self.assertEqual(json.loads(card.read_text(encoding='utf8')), scored)
        self.assertFalse(card.stat().st_mode & 0o222)
        from rasbot.evolution.development_workspace import write_history_index
        from unittest.mock import patch
        next_index = path.with_name('next-index.json')
        with patch('rasbot.version_management.evaluation.TemporaryDirectory', side_effect=AssertionError('rewrote scorecard')):
            write_history_index(self.evo.store, run, next_index)
        self.assertEqual(json.loads(next_index.read_text(encoding='utf8')), list(entries.values()))
        path.write_text('[]', encoding='utf8')
        self.assertIn(str(path), changes(dev)['modified'])

class SimplifiedMaterialTests(unittest.TestCase):
    def test_version_tool_matches_delivery_and_detects_changes(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import subprocess, sys
        from rasbot.precision.development.version_tool import install
        from rasbot.precision.development.sources import collect
        with TemporaryDirectory() as folder:
            root=Path(folder); candidate=root/'execution-package'; candidate.mkdir()
            (candidate/'custom').mkdir(); (candidate/'custom/settings.yaml').write_text('enabled: true')
            tool=install(root)
            version=subprocess.check_output([sys.executable,'-B',str(tool)],text=True).strip()
            files=collect(candidate, [])
            self.assertEqual(set(root.iterdir()), {candidate, tool})
            report={'status':'completed','review':{'status':'passed','findings':'checked','version':version}}
            validate_delivery(json.dumps(report),version_from_hashes(hashes(files)))
            (candidate/'custom/settings.yaml').write_text('enabled: false')
            with self.assertRaises(ValueError): validate_delivery(json.dumps(report),version_from_hashes(hashes(collect(candidate, []))))
    def test_index_preserves_raw_records_and_directory_entry_without_traversal(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        import sqlite3
        from rasbot.evolution.evidence_index import build
        with TemporaryDirectory() as folder:
            root=Path(folder); workspace=root/'history'; workspace.mkdir()
            (workspace/'raw.log').write_text('full error')
            db=sqlite3.connect(root/'fixture-sessions.db')
            db.execute('CREATE TABLE updates(seq,session,kind,body,received_ms)')
            raw={'rawInput':{'command':'example'},'rawOutput':'complete output'}
            db.execute('INSERT INTO updates VALUES(1,?,?,?,0)',('sid','tool',json.dumps(raw)));db.commit();db.close()
            task={'id':'task','slug':'op','version':'old','state':'execution_failed','events':[],
                  'result':{'session_id':'sid','workspace':str(workspace),'report_path':str(root/'missing.json'),'error':'x'*3000}}
            from unittest.mock import patch
            with patch('os.walk', side_effect=AssertionError('Unexpected recursive traversal')):
                evidence=build(task,root/'index',root)
            index=json.loads(Path(evidence['evidence_index']).read_text())
            self.assertTrue(any(e['path']==str(workspace) and e['kind']=='directory' for e in index['artifacts']))
            self.assertFalse(any(e['path']==str(workspace/'raw.log') for e in index['artifacts']))
            self.assertTrue(any(e['status']=='missing' for e in index['artifacts']))
            self.assertEqual(json.loads(Path(index['record']).read_text())['result']['error'],'x'*3000)
            self.assertEqual(json.loads(Path(index['raw_session_records'][0]).read_text())[0]['body'],raw)


class ActivityTests(unittest.TestCase):
    def test_activity_uses_metadata_and_stable_update_time(self):
        from rasbot.evolution.engine_development import update_activity
        dev = {}
        tool = {'type': 'tool', 'toolCallId': 'check', 'name': '独立检查',
                'state': {'status': 'in_progress', 'rawOutput': 'private output',
                          'content': ['private input']}}
        context = [{'content': [{'type': 'text', 'text': 'private conversation'}, tool]}]
        self.assertTrue(update_activity(dev, context))
        self.assertFalse(update_activity(dev, context))
        self.assertNotIn('private', json.dumps(dev))
        tool['state']['status'] = 'completed'
        tool['time'] = {'updated': 1796194748778}
        self.assertTrue(update_activity(dev, context))
        self.assertEqual(dev['activities'][-1]['time'], 1796194748778)
        self.assertEqual(dev['activities'][-1]['status'], 'completed')

    def test_late_completion_is_latest_and_history_is_bounded(self):
        from rasbot.evolution.engine_development import update_activity
        tools = [{'type': 'tool', 'toolCallId': str(i), 'name': 'check',
                  'time': {'updated': 1000 + i}, 'state': {'status': 'completed'}}
                 for i in range(40)]
        tools[0]['time']['updated'] = 9000
        dev = {}
        update_activity(dev, [{'content': tools}])
        self.assertEqual(len(dev['activities']), 30)
        self.assertEqual(dev['activities'][-1]['id'], '0')
        self.assertFalse(update_activity(dev, [{'content': tools}]))
