from hardware_fixture import configure_queue, mock_queue_probe
import json
import unittest
from unittest.mock import patch
import test_agent_runtime
from test_service import FakeClient
from rasbot.evolution import Evolution
from rasbot.opencode_service import Service


class EvolutionTests(unittest.TestCase):
    def setUp(self):
        mock_queue_probe(self)
        test_agent_runtime.AgentTests.setUp(self)
        (self.repo / 'tasks/holdout').mkdir()
        (self.repo / 'prompts/holdout.md').write_text('Held-out task')
        self.runtime.store.transition(self.task, 'prepared', 'completed', {'validation': {'passed': True}})
        self.client = FakeClient()
        # Freeze a real miniature Git worktree; remote hardware is exercised separately.
        import subprocess
        subprocess.run(['git','init','-q', str(self.repo)], check=True)
        (self.repo / 'scripts').mkdir(exist_ok=True)
        (self.repo / 'scripts/verify_precision_report.py').write_text('# test verifier')
        configure_queue(self.runtime.store.root)
        from rasbot.runtime import Runtime
        self.runtime = Runtime(self.runtime.store, self.repo)
        self.evo = Evolution(self.runtime, Service(self.runtime, self.client))
        self.model = {'id': 'fixed', 'providerID': 'test'}

    def test_formal_run_starts_with_current_precision_benchmark(self):
        run = self.evo.create([], ["sample", "holdout"], self.model)
        self.assertEqual(run["state"], "diagnosis_pending")
        self.assertEqual(run["policy"]["promotion_policy"], "precision-suite")

    def create(self):
        run = self.evo.create([], ['sample', 'holdout'], self.model)
        run['state'] = 'planned'
        return self.evo.save(run)

    def proposal(self, run, plan=None):
        # Begin this proposal unit test at the persisted post-diagnosis boundary.
        run.update(state='planned', evidence=[{'task_id': self.task, 'slug': 'sample', 'source': 'current_baseline'}])
        self.evo.save(run)
        self.evo.tick(run['id'])
        original = self.client.request
        proposal = {'diagnosis': 'tool failures', 'agent_instructions': 'Use native file tools.', 'meta_evaluation': 'Coverage is not validated by counts.'}
        if plan is not None:
            proposal['plan'] = plan
        def request(method, path, body=None):
            if path.endswith('/context'):
                return {'data': [{'type': 'assistant', 'content': [{'type': 'text', 'text': json.dumps(proposal)}]}, {'type': 'idle', 'outcome': 'succeeded'}]}
            return original(method, path, body)
        self.client.request = request
        return self.evo.tick(run['id'])

    def test_source_proposal_preserves_verbatim_execution_evidence(self):
        run = self.create()
        evidence = 'Only propose an overlay.'
        run['evidence'] = [{'observation': evidence}]
        self.evo.save(run)
        self.evo.tick(run['id'])
        prompt = next(b['text'] for _, p, b in self.client.calls if p.endswith('/prompt'))
        self.assertIn(json.dumps({'observation': evidence}), prompt)
        self.assertIn('scripts/verify_schema.py', prompt)

    def test_candidate_is_immutable_child_and_meta_advisory(self):
        r = self.proposal(self.create())
        self.assertEqual(len(r['trials']), 1)
        with self.runtime.store.connect() as c:
            child = c.execute('SELECT parent,body FROM versions WHERE id=?', (r['candidate'],)).fetchone()
        self.assertEqual(child[0], r['baseline'])
        self.assertNotIn('meta_evaluation', json.loads(child[1]))
        self.assertEqual(r['policy']['max_trials'], 2 * len(r['slugs']))
        prompt = next(b['text'] for _, p, b in self.client.calls if p.endswith('/prompt'))
        self.assertIn('parent_execution_overlay', prompt)
        self.assertNotIn('You plan AI reliability experiments.', prompt)




    def test_changed_inputs_invalidate_experiment(self):
        (self.repo / 'tasks/sample/config').write_text('old')
        r = self.create()
        (self.repo / 'tasks/sample/config').write_text('new')
        self.assertEqual(self.evo.tick(r['id'])['state'], 'inconclusive')

    def test_missing_prompt_fails_before_model_submission(self):
        (self.repo / 'prompts/holdout.md').unlink()
        with self.assertRaises(ValueError): self.create()
        self.assertEqual(self.client.calls, [])

    def test_evaluator_source_is_preserved(self):
        from pathlib import Path
        r = self.create()
        self.assertTrue((Path(r['root']) / 'evaluator-snapshot/evolution.py').is_file())

    def test_integrity_failure_stops_active_trial(self):
        r = self.proposal(self.create())
        t = r['trials'][0]['task_id']
        self.runtime.store.transition(t, 'queued', 'engine_running', {})
        (self.repo / 'prompts/sample.md').write_text('changed')
        self.assertEqual(self.evo.tick(r['id'])['state'], 'cancelling')
        self.assertEqual(self.runtime.store.get(t)['state'], 'stopping')
        from rasbot.precision_workflow import PrecisionWorkflows
        flows = PrecisionWorkflows(self.runtime, self.evo.engine)
        with patch('rasbot.ordinary_precision.stop_execution', return_value=True) as stop:
            flows.advance_once(flows.detail(t))
            stop.assert_called_once()
        self.assertEqual(self.evo.tick(r['id'])['state'], 'inconclusive')

    def test_uncertain_prompt_is_not_replayed(self):
        r = self.create(); self.client.fail_prompt = True
        with self.assertRaises(RuntimeError): self.evo.tick(r['id'])
        self.assertEqual(self.evo.tick(r['id'])['state'], 'proposal_unknown')
        self.assertEqual(sum(p.endswith('/prompt') for _, p, _ in self.client.calls), 1)

    def test_rejects_unresolved_model_and_duplicate_operators(self):
        with self.assertRaises(ValueError): self.evo.create([], ['sample', 'holdout'])
        with self.assertRaisesRegex(ValueError, '不同的独立评测算子'):
            self.evo.create([], ['sample', 'sample'], self.model)

    def test_proposer_tool_call_rejected(self):
        r = self.create(); self.evo.tick(r['id'])
        original = self.client.request
        self.client.request = lambda method, path, body=None: ({'data': [{'type': 'assistant', 'content': [{'type': 'tool', 'name': 'shell'}]}]} if path.endswith('/context') else original(method,path,body))
        self.assertEqual(self.evo.tick(r['id'])['state'], 'failed')

    def test_proposal_budget_waits_for_idle(self):
        r = self.evo.tick(self.create()['id'])
        r['started'] = '2000-01-01T00:00:00+00:00'
        self.evo.save(r)
        original = self.client.request
        self.client.request = lambda method, path, body=None: ({'data': []} if path.endswith('/context') else original(method, path, body))
        self.assertEqual(self.evo.tick(r['id'])['state'], 'cancelling')
        self.client.request = lambda method, path, body=None: ({'data': [{'type': 'idle', 'outcome': 'cancelled'}]} if path.endswith('/context') else original(method, path, body))
        self.assertEqual(self.evo.tick(r['id'])['state'], 'inconclusive')

    def test_restart_reads_persisted_state(self):
        r = self.create()
        restarted = Evolution(self.runtime, self.evo.engine)
        self.assertEqual(restarted.get(r['id'])['evaluator_id'], r['evaluator_id'])

    def test_cancel_waits_for_engine_terminal_state(self):
        r = self.proposal(self.create())
        identity = r['trials'][0]['task_id']
        self.runtime.store.transition(identity, 'queued', 'engine_running', {})
        self.assertEqual(self.evo.cancel(r['id'])['state'], 'cancelling')
        from rasbot.precision_workflow import PrecisionWorkflows
        flows = PrecisionWorkflows(self.runtime, self.evo.engine)
        with patch('rasbot.ordinary_precision.stop_execution', side_effect=[False, True]):
            flows.advance_once(flows.detail(identity))
            self.assertEqual(self.evo.tick(r['id'])['state'], 'cancelling')
            flows.advance_once(flows.detail(identity))
        self.assertEqual(self.evo.tick(r['id'])['state'], 'cancelled')


class AgentConcurrencyTests(unittest.TestCase):
    setUp = EvolutionTests.setUp
    create = EvolutionTests.create
    def test_other_agent_run_does_not_block_current_agent(self):
        r=self.create()
        r['agent_id']='other'
        self.evo.save(r)
        current=self.create()
        with self.assertRaisesRegex(ValueError, '当前 Agent'):
            self.create()
        self.assertEqual(self.evo.page()['active_agents'], ['other','precision'])
        current['state']='cancelling'; self.evo.save(current)
        self.assertIn('precision',self.evo.page()['active_agents'])
        current['state']='cancelled'; self.evo.save(current)
        self.assertEqual(self.evo.page()['active_agents'], ['other'])
        self.create()

    def test_activity_is_not_limited_to_current_history_page(self):
        active=self.create()
        with self.runtime.store.connect() as c:
            for i in range(6):
                c.execute('INSERT INTO evolution_runs VALUES(?,?,?)',('terminal'+str(i),json.dumps({'id':str(i),'agent_id':'other','state':'rejected'}),'9999'+str(i)))
        page=self.evo.page()
        self.assertNotIn(active['id'],[r['id'] for r in page['runs']])
        self.assertEqual(page['active_agents'],['precision'])
