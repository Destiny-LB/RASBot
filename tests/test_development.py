import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import test_evolution
from rasbot.precision_development import collect
from rasbot.evolution import Evolution


class DevelopmentTests(unittest.TestCase):
    setUp = test_evolution.EvolutionTests.setUp

    def ready(self):
        run = self.evo.create([], ['sample', 'holdout'], self.model, development=True)
        def prepare(runtime, slug, target, files):
            workspace = target / 'workspace'; (workspace / '01_generate/src').mkdir(parents=True)
            (workspace / '01_generate/src/kernel.cpp').write_text('protected')
            return str(workspace), {}
        with patch('rasbot.precision_toolchain.prepare', side_effect=prepare):
            return test_evolution.EvolutionTests.proposal(self, run)

    def idle(self, tools=True):
        context = [{'type':'assistant','content': ([{'type':'tool','name':'shell','state':{'status':'completed'}}] if tools else [])},
                   {'type':'idle','outcome':'succeeded'}]
        self.client.session_context.return_value = context

    def test_incomplete_development_record_stops_before_session(self):
        run = self.ready()
        for key in ('reference_files', 'parent_file_hashes', 'initial_file_hashes'):
            with self.subTest(key=key):
                value = run['development'].pop(key)
                self.evo.save(run)
                calls = len(self.client.method_calls)
                stopped = self.evo.tick(run['id'])
                self.assertEqual(stopped['state'], 'failed')
                self.assertIn(key, stopped['reason'])
                self.assertEqual(len(self.client.method_calls), calls)
                run['development'][key] = value

    def test_edit_trial_freeze_and_separate_formal_workspaces(self):
        run = self.ready()
        self.assertEqual(run['state'], 'development_ready')
        self.assertEqual(run['trials'], [])
        self.assertNotIn('candidate', run)
        run = self.evo.tick(run['id'])
        (Path(run['development']['package'])/'scripts/generation/helper.py').write_bytes(b'print(2)\r\n')
        self.idle()
        restarted = Evolution(self.runtime, self.evo.engine)
        with patch('rasbot.development_checks.check', return_value={'passed': True}):
            run = restarted.tick(run['id'])
        self.assertEqual(run['state'], 'native_cell')
        self.assertEqual(run['development']['status'], 'frozen')
        self.assertEqual(len(run['trials']), 1)
        with self.runtime.store.connect() as c:
            body = json.loads(c.execute('SELECT body FROM versions WHERE id=?',(run['candidate'],)).fetchone()[0])
        self.assertEqual(body['execution_files']['scripts/generation/helper.py'], 'print(2)\r\n')
        self.assertEqual((self.repo/'scripts/generation/helper.py').read_text(), 'print(1)\n')
        self.assertTrue(all(self.runtime.store.get(t['task_id'])['result']=={} for t in run['trials']))

    def test_unchanged_parent_is_not_evaluated_as_a_candidate(self):
        run = self.ready()
        self.evo.tick(run['id'])
        self.idle()
        with patch('rasbot.development_checks.check', return_value={'passed': True}):
            run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'rejected')
        self.assertNotIn('candidate', run)
        self.assertEqual(run['trials'], [])

    def test_protected_task_change_rejects_freeze(self):
        run=self.evo.tick(self.ready()['id']); self.idle()
        (Path(run['development']['workspace'])/'01_generate/src/kernel.cpp').write_text('changed')
        run=self.evo.tick(run['id'])
        self.assertEqual(run['state'],'failed'); self.assertEqual(run['trials'],[])
        self.assertEqual(run['development']['check']['validation']['asset_changes']['modified'], ['01_generate/src/kernel.cpp'])

    def test_no_tool_trial_cannot_freeze(self):
        run=self.evo.tick(self.ready()['id']); self.idle(False)
        self.assertEqual(self.evo.tick(run['id'])['state'],'failed')

    def test_timeout_stops_development(self):
        run=self.evo.tick(self.ready()['id']); self.idle()
        run['development']['started']='2000-01-01T00:00:00+00:00';self.evo.save(run)
        result=self.evo.tick(run['id'])
        self.assertEqual(result['state'],'inconclusive')
        self.client.interrupt_session.assert_called()

    def test_unknown_request_not_replayed(self):
        run=self.ready();self.client.send_prompt.side_effect = RuntimeError('response lost')
        with self.assertRaises(RuntimeError):self.evo.tick(run['id'])
        count=len(self.client.method_calls)
        self.assertEqual(self.evo.tick(run['id'])['state'],'development_unknown')
        self.assertEqual(len(self.client.method_calls),count)

    def test_deleted_disallowed_and_invalid_sources_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'scripts/generation').mkdir(parents=True)
            with self.assertRaises(ValueError):collect(root,['scripts/base.py'], {})
            (root/'scripts/base.py').write_text('def broken(')
            with self.assertRaises(ValueError):collect(root,[], {})
            (root/'scripts/base.py').write_text('print(1)')
            (root/'scripts/create_workspace.py').write_text('print(1)')
            with self.assertRaises(ValueError):collect(root,[], {})

    def test_budget_reserves_development_without_extending_round(self):
        run=self.ready();p=run['policy']
        self.assertNotIn('round_seconds',p)
        self.assertNotIn('deadline',run)
        self.assertEqual(p['max_trials'],4)

    def test_relay_keeps_budget_and_is_bounded(self):
        run = self.evo.tick(self.ready()['id']); self.idle()
        started = run['development']['started']
        with patch('rasbot.development_checks.check', return_value={'passed': False}):
            for index in range(3):
                run = self.evo.tick(run['id'])
                self.assertEqual(run['development']['started'], started)
                self.assertEqual(run['trials'], [])
                if index < 2:
                    self.assertEqual(run['state'], 'development_ready')
                    run = self.evo.tick(run['id'])
            self.assertEqual(run['state'], 'failed')
            self.assertEqual(len(run['development']['episodes']), 3)

    def test_checkpoint_tampering_blocks_new_session(self):
        run = self.evo.tick(self.ready()['id']); self.idle()
        with patch('rasbot.development_checks.check', return_value={'passed': False}):
            run = self.evo.tick(run['id'])
        (Path(run['development']['package'])/'scripts/generation/helper.py').write_text('print(99)')
        count = len(self.client.method_calls)
        self.assertEqual(self.evo.tick(run['id'])['state'], 'failed')
        self.assertEqual(len(self.client.method_calls), count)
