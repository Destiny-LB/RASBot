from hardware_fixture import configure_queue, mock_queue_probe
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from rasbot.core import Store
from rasbot.runtime import Runtime
from engine_fixture import mock_client
from rasbot.evolution.runner import Evolution
from rasbot.task_management.sessions import Service


class EvolutionTests(unittest.TestCase):
    def setUp(self):
        mock_queue_probe(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.repo = root / 'repo'
        (self.repo / 'tasks/sample').mkdir(parents=True)
        (self.repo / 'tasks/holdout').mkdir()
        (self.repo / 'prompts').mkdir()
        (self.repo / 'prompts/sample.md').write_text('Original task facts')
        (self.repo / 'prompts/holdout.md').write_text('Held-out task')
        self.client = mock_client()
        # Freeze a real miniature Git worktree; remote hardware is exercised separately.
        subprocess.run(['git','init','-q', str(self.repo)], check=True)
        (self.repo / 'openskill').mkdir()
        (self.repo / 'openskill/01_generate_test_rules.md').write_text('Write report/constraints.md')
        (self.repo / 'scripts/generation').mkdir(parents=True)
        (self.repo / 'scripts/generation/helper.py').write_text('print(1)\n')
        (self.repo / 'scripts/verify_precision_report.py').write_text('# test verifier')
        store = Store(root / 'state')
        configure_queue(store.root)
        self.runtime = Runtime(store, self.repo)
        self.task = store.create('precision', 'sample', self.runtime.baseline_for('precision'))
        store.transition(self.task, 'queued', 'task_succeeded', {'validation': {'passed': True}})
        self.evo = Evolution(self.runtime, Service(self.runtime, self.client))
        self.model = {'id': 'fixed', 'providerID': 'test'}

    def test_tick_and_cancel_reject_another_engine_at_same_address(self):
        run = self.evo.create([], ['sample', 'holdout'], self.model, evolution_goal='Improve diagnostic coverage')
        self.client.engine_id = 'dsh'
        for action in (self.evo.tick, self.evo.cancel):
            with self.subTest(action=action.__name__), self.assertRaisesRegex(ValueError, 'different engine'):
                action(run['id'])
        self.assertEqual(self.evo.get(run['id'])['state'], run['state'])

    def test_formal_run_starts_with_current_precision_benchmark(self):
        run = self.evo.create([], ["sample", "holdout"], self.model, evolution_goal='Improve diagnostic coverage')
        self.assertEqual(run["state"], "diagnosis_pending")
        self.assertEqual(run["policy"]["promotion_policy"], "precision-suite")

    def test_archived_failure_distinguishes_diagnosis_and_paired_evaluation(self):
        from rasbot.evolution.experience import Experience
        from rasbot.precision.execution.workflow import PrecisionWorkflows

        workflow = PrecisionWorkflows(self.runtime, self.evo.engine)
        for stage in ('diagnosis', 'evaluation'):
            with self.subTest(stage=stage):
                run = self.evo.create([], ['sample', 'holdout'], self.model, evolution_goal='Improve diagnostic coverage')
                run = self.evo.tick(run['id'])
                if stage == 'evaluation':
                    # Enter proposal processing with the baseline trial retained.
                    run = self.proposal(run)
                    self.assertEqual(run['trials'][-1]['role'], 'candidate')
                workflow.stop(run['trials'][-1]['task_id'], from_evolution=True)
                failed = self.evo.tick(run['id'])
                self.assertEqual(failed['state'], 'inconclusive')
                archived = Experience(self.runtime.store).list('precision')[0]
                self.assertEqual(archived['run_id'], run['id'])
                self.assertEqual(archived['failure_stage'], stage)
                self.assertEqual(archived['diagnostic']['stage'], stage)

    def test_precision_accepts_four_independent_evaluation_tasks(self):
        slugs = ['sample', 'holdout', 'other', 'another', 'fourth']
        for slug in slugs[2:]:
            (self.repo / 'tasks' / slug).mkdir()
            (self.repo / 'prompts' / (slug + '.md')).write_text('Evaluation task')
        run = self.evo.create([], slugs, self.model, evolution_goal='Improve diagnostic coverage')
        self.assertEqual(run['slugs'], slugs)
        self.assertEqual(run['policy']['max_trials'], 10)
        self.assertNotIn('trial_seconds', run['policy'])

    def test_precision_rejects_historical_task_injection(self):
        with self.assertRaisesRegex(ValueError, 'current baseline'):
            self.evo.create([self.task], ['sample', 'holdout'], self.model, evolution_goal='Improve diagnostic coverage')

    def create(self):
        run = self.evo.create([], ['sample', 'holdout'], self.model, evolution_goal='Improve diagnostic coverage')
        run.update(state='planned', stage='proposal')
        return self.evo.save(run)

    def test_missing_mode_stops_before_proposal_session(self):
        for field in ('file_evolution', 'development_enabled'):
            with self.subTest(field=field):
                run = self.create()
                del run[field]
                self.evo.save(run)
                calls = len(self.client.method_calls)
                result = self.evo.tick(run['id'])
                self.assertEqual(result['state'], 'inconclusive')
                self.assertIn(field, result['reason'])
                self.assertEqual(len(self.client.method_calls), calls)

    def proposal(self, run, extra=None):
        # Begin this proposal unit test at the persisted post-diagnosis boundary.
        run.update(state='planned', stage='proposal', evidence=[{'task_id': self.task, 'slug': 'sample', 'source': 'current_baseline'}])
        self.evo.save(run)
        self.evo.tick(run['id'])
        proposal = {'diagnosis': 'tool failures', 'meta_evaluation': 'Coverage is not validated by counts.'}
        if not run['development_enabled']:
            proposal['file_changes'] = {'prompts/fragments/diagnosis.md': 'Check the native task evidence.'}
        if extra:
            proposal.update(extra)
        self.client.session_context.return_value = [{'type': 'assistant', 'content': [{'type': 'text', 'text': json.dumps(proposal)}]}, {'type': 'idle', 'outcome': 'succeeded'}]
        return self.evo.tick(run['id'])

    def test_source_proposal_preserves_verbatim_execution_evidence(self):
        run = self.create()
        evidence = 'Only propose an overlay.'
        run['evidence'] = [{'observation': evidence}]
        self.evo.save(run)
        self.evo.tick(run['id'])
        prompt = self.client.send_prompt.call_args.args[1]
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
        prompt = self.client.send_prompt.call_args.args[1]
        self.assertNotIn('parent_execution_overlay', prompt)
        self.assertNotIn('agent_instructions', prompt)
        self.assertNotIn('agent_instructions', json.loads(child[1]))
        self.assertNotIn('You plan AI reliability experiments.', prompt)




    def test_file_proposal_rejects_external_instructions_and_empty_patch(self):
        for extra in ({'agent_instructions': 'external'}, {'file_changes': {}}):
            run = self.proposal(self.create(), extra=extra)
            self.assertIn('proposal_errors', run)
            self.assertNotIn('candidate', run)
            run.update(state='failed')
            self.evo.save(run)

    def test_changed_inputs_invalidate_experiment(self):
        (self.repo / 'tasks/sample/config').write_text('old')
        r = self.create()
        (self.repo / 'tasks/sample/config').write_text('new')
        self.assertEqual(self.evo.tick(r['id'])['state'], 'inconclusive')

    def test_operator_can_enter_evaluation_without_a_prebuilt_prompt(self):
        (self.repo / 'prompts/holdout.md').unlink()
        self.assertIn('holdout', self.create()['slugs'])

    def test_task_defaults_can_change_without_invalidating_the_evolution_task(self):
        from rasbot.precision.package import WORKSPACE_DEFAULTS
        defaults = [self.repo / 'tasks' / 'holdout' / name for name in WORKSPACE_DEFAULTS]
        for path in defaults:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{}')
        run = self.create()
        for path in defaults:
            path.write_text('{"changed":true}')
        self.assertTrue(self.evo.unchanged(run))
        self.assertFalse(any(str(path) in run['assets'] for path in defaults))

    def test_evaluator_source_is_preserved(self):
        from pathlib import Path
        r = self.create()
        snapshot = Path(r['root']) / 'evaluator-snapshot'
        for relative in ('evolution/runner.py', 'evolution/trials.py', 'task_management/service.py',
                         'task_management/lifecycle.py', 'precision/execution/driver.py', 'precision/execution/workflow.py',
                         'task_management/sessions.py', 'task_management/analysis.py',
                         'engines/contract.py', 'engines/acp_client.py', 'engines/models.py', 'precision/development/check_budget.py',
                         f"engines/{r['engine_id']}.py"):
            self.assertTrue((snapshot / relative).is_file(), relative)

    def test_only_evolution_task_dependencies_can_invalidate_selected_tasks(self):
        import inspect
        from rasbot.evolution import runner
        from rasbot.evolution.experience import Experience
        from rasbot.precision import trial_protocol
        source = Path(runner.__file__).resolve().parents[1]
        package = self.repo.parent / 'package'
        shutil.copytree(source, package,
                        ignore=shutil.ignore_patterns('__pycache__', '*.html'))
        with patch.object(runner, '__file__', str(package / 'evolution/runner.py')):
            run = self.evo.create([], ['sample', 'holdout'], self.model, evolution_goal='Improve diagnostic coverage')
        (package / 'evolution/selection.py').write_text('# changed task recommendation')
        self.assertTrue(self.evo.unchanged(run))
        started = self.evo.tick(run['id'])
        self.assertEqual(len(started['trials']), 1)
        for function in (Experience.list, trial_protocol.pool, trial_protocol.recommend):
            with self.subTest(function=function.__name__):
                relative = Path(inspect.getfile(function)).resolve().relative_to(source)
                with (package / relative).open('a', encoding='utf-8') as module:
                    module.write('\n# Changed display logic\n')
                current = self.evo.tick(run['id'])
                self.assertEqual(current['state'], 'native_cell')
                self.assertEqual(current['trials'], started['trials'])
        (package / 'precision/benchmark/scoring.py').write_text('# changed benchmark')
        stopped = self.evo.tick(run['id'])
        self.assertEqual(stopped['state'], 'inconclusive')
        self.assertEqual(stopped['reason'], 'Pinned evaluator or task assets changed')

    def test_invalid_evaluator_declaration_creates_no_snapshot(self):
        from rasbot.precision import trial_protocol
        absolute = Path(trial_protocol.__file__).resolve().as_posix()
        for name in ('precision/../agents.py', absolute):
            with self.subTest(name=name), patch.object(trial_protocol, 'evaluator_modules', (name,)):
                with self.assertRaisesRegex(ValueError, 'Invalid evaluator module path'):
                    self.evo.create([], ['sample', 'holdout'], self.model, evolution_goal='Improve diagnostic coverage')
        self.assertEqual(self.evo.list(), [])
        self.assertFalse(list((self.runtime.store.root / 'evolution').glob('*/evaluator-snapshot')))

    def test_integrity_failure_stops_active_trial(self):
        r = self.proposal(self.create())
        t = r['trials'][0]['task_id']
        self.runtime.store.transition(t, 'queued', 'engine_running', {})
        (self.repo / 'prompts/sample.md').write_text('changed')
        self.assertEqual(self.evo.tick(r['id'])['state'], 'cancelling')
        self.assertEqual(self.runtime.store.get(t)['state'], 'stopping')
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        flows = PrecisionWorkflows(self.runtime, self.evo.engine)
        with patch('rasbot.precision.execution.driver.stop_execution', return_value=True) as stop:
            flows.advance_once(flows.detail(t))
            stop.assert_called_once()
        self.assertEqual(self.evo.tick(r['id'])['state'], 'inconclusive')

    def test_uncertain_prompt_is_not_replayed(self):
        r = self.create(); self.client.send_prompt.side_effect = RuntimeError('response lost')
        with self.assertRaises(RuntimeError): self.evo.tick(r['id'])
        self.assertEqual(self.evo.tick(r['id'])['state'], 'proposal_unknown')
        self.assertEqual(self.client.send_prompt.call_count, 1)

    def test_rejects_unresolved_model_and_duplicate_operators(self):
        self.client.current_model = Mock(side_effect=ValueError('无法确定执行引擎当前使用的模型'))
        with self.assertRaises(ValueError): self.evo.create([], ['sample', 'holdout'], evolution_goal='Improve diagnostic coverage')
        with self.assertRaisesRegex(ValueError, '不同的独立评测算子'):
            self.evo.create([], ['sample', 'sample'], self.model, evolution_goal='Improve diagnostic coverage')

    def test_planner_read_tool_is_allowed(self):
        r = self.create(); self.evo.tick(r['id'])
        self.client.session_context.return_value = [{'type':'assistant','content':[
            {'type':'tool','name':'read','state':{'kind':'read','status':'completed'}}]}]
        self.assertEqual(self.evo.tick(r['id'])['state'], 'proposing')
        self.client.set_tool_policy.assert_called_once()

    def test_proposer_tool_call_rejected(self):
        r = self.create(); self.evo.tick(r['id'])
        self.client.session_context.return_value = [{'type': 'assistant', 'content': [{'type': 'tool', 'name': 'shell'}]}]
        self.assertEqual(self.evo.tick(r['id'])['state'], 'failed')

    def test_proposal_has_no_elapsed_time_limit(self):
        r = self.evo.tick(self.create()['id'])
        r['started'] = '2000-01-01T00:00:00+00:00'
        self.evo.save(r)
        self.client.session_context.return_value = []
        self.assertEqual(self.evo.tick(r['id'])['state'], 'proposing')
        self.client.interrupt_session.assert_not_called()

    def test_restart_reads_persisted_state(self):
        r = self.create()
        restarted = Evolution(self.runtime, self.evo.engine)
        self.assertEqual(restarted.get(r['id'])['evaluator_id'], r['evaluator_id'])

    def test_cancel_waits_for_engine_terminal_state(self):
        r = self.proposal(self.create())
        identity = r['trials'][0]['task_id']
        self.runtime.store.transition(identity, 'queued', 'engine_running', {})
        self.assertEqual(self.evo.cancel(r['id'])['state'], 'cancelling')
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        flows = PrecisionWorkflows(self.runtime, self.evo.engine)
        with patch('rasbot.precision.execution.driver.stop_execution', side_effect=[False, True]):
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
