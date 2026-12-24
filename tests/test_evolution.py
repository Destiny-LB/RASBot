from rasbot.evolution.engine_development import version_from_hashes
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
    def independent_task(self, slug):
        from rasbot.precision.benchmark.catalog import INDEPENDENT_PROFILES
        from rasbot.precision.benchmark.rubric import SCHEMA
        binding = patch.dict(INDEPENDENT_PROFILES, {slug: INDEPENDENT_PROFILES['ops-math-v900-aclnnAbs']})
        binding.start()
        self.addCleanup(binding.stop)
        path = self.repo / 'tasks' / slug / SCHEMA
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('aclnn_name: Abs\ninputs: [{name: input, type: tensor, required: true, dtypes: {values: [fp32]}}]')

    def setUp(self):
        mock_queue_probe(self)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.repo = root / 'repo'
        (self.repo / 'tasks/sample').mkdir(parents=True)
        EvolutionTests.independent_task(self, 'holdout')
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
        store = Store(root / 'state')
        configure_queue(store.root)
        for slug in ('ops-math-v910-aclnnLog1p', 'ops-nn-v910-aclnnScatterAdd'):
            (self.repo / 'tasks' / slug).mkdir()
        self.runtime = Runtime(store, self.repo)
        self.task = store.create('precision', 'sample', self.runtime.baseline_for('precision'))
        store.transition(self.task, 'queued', 'task_succeeded', {'session_id':'historical-session','validation': {'passed': True}})
        self.evo = Evolution(self.runtime, Service(self.runtime, self.client))
        self.model = {'id': 'fixed', 'providerID': 'test'}

    def test_optional_baseline_defaults_to_adopted_version(self):
        current = self.runtime.adopted('precision')
        self.assertEqual(self.create()['baseline'], current)

    def test_explicit_baseline_accepts_historical_versions(self):
        store = self.runtime.store
        original = self.runtime.baseline_for('precision')
        current = store.version(store.versions.load(original), original)
        with store.connect() as db:
            db.execute('INSERT INTO adopted_versions(domain, version) VALUES(?, ?)', ('precision', current))
        foreign = store.version(dict(store.versions.load(original), agent_id='other'))
        for version in (foreign, current[:8], 'unknown', ''):
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.evo.create([self.task], ['holdout'], self.model, evolution_goal='coverage',
                                baseline_version=version)
        self.assertEqual(self.evo.list(), [])
        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='coverage',
                              baseline_version=original)
        self.assertEqual(run['baseline'], original)
        self.assertTrue(run['evidence'][0]['matches_development_baseline'])
        run = self.deliver_candidate(run)
        with store.connect() as db:
            self.assertEqual(db.execute('SELECT parent FROM versions WHERE id=?', (run['candidate'],)).fetchone()[0], original)
        self.assertEqual(store.get(run['trials'][0]['task_id'])['version'], original)
        self.assertEqual(self.runtime.adopted(), current)

    def test_tick_and_cancel_reject_another_engine_at_same_address(self):
        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve diagnostic coverage')
        self.client.engine_id = 'dsh'
        for action in (self.evo.tick, self.evo.cancel):
            with self.subTest(action=action.__name__), self.assertRaisesRegex(ValueError, 'different engine'):
                action(run['id'])
        self.assertEqual(self.evo.get(run['id'])['state'], run['state'])

    def test_archived_evaluation_failure_keeps_historical_diagnosis(self):
        from rasbot.precision.execution.workflow import PrecisionWorkflows
        run=self.create()
        evidence=run['evidence']
        run=self.deliver_candidate(run)
        self.assertEqual(run['trials'][-1]['role'],'baseline')
        PrecisionWorkflows(self.runtime,self.evo.engine).stop(run['trials'][-1]['task_id'],from_evolution=True)
        failed=self.evo.tick(run['id'])
        self.assertEqual(failed['state'],'inconclusive')
        stored = self.evo.get(run['id'])
        self.assertEqual(stored['stage'], 'evaluation')
        self.assertEqual(stored['evidence'], evidence)
        with self.assertRaisesRegex(ValueError, '演进记录引用'):
            self.runtime.store.delete_task(self.task)

    def test_independent_evaluation_count_is_one_or_two(self):
        for slug in ('other','another'):
            (self.repo/'tasks'/slug).mkdir()
            (self.repo/'prompts'/(slug+'.md')).write_text('Evaluation task')
        with self.assertRaisesRegex(ValueError,'1～2'):
            self.evo.create([self.task],['holdout','other','another'],self.model,evolution_goal='coverage')
        self.independent_task('other')
        run=self.evo.create([self.task],['holdout','other'],self.model,evolution_goal='coverage')
        self.assertEqual(len(run['benchmark']['tasks']), 4)


    def test_missing_fixed_task_blocks_selection_and_start(self):
        from rasbot.evolution.selection import Selection
        selection = Selection(self.runtime)
        missing = 'ops-nn-v910-aclnnScatterAdd'
        available = [s for s in selection.agent.catalog() if s != missing]
        request = {'source_ids': [self.task], 'slugs': ['holdout']}
        with patch.object(selection.agent, 'catalog', return_value=available):
            choices = selection.recommend()
            self.assertFalse(choices['benchmark_ready'])
            self.assertFalse(choices['ready'])
            self.assertIn(missing, choices['reason'])
            for inputs in (request, {'source_ids': [self.task]}):
                with self.assertRaisesRegex(ValueError, missing):
                    self.evo.create(*selection.start_inputs(inputs), self.model, evolution_goal='coverage')
            with self.assertRaisesRegex(ValueError, missing):
                self.evo.create([self.task], ['holdout'], self.model, evolution_goal='coverage')
        self.assertEqual(self.evo.list(), [])

    def test_unreadable_operator_schema_reports_same_reason_for_all_start_paths(self):
        from rasbot.evolution.selection import Selection
        selection = Selection(self.runtime)
        with patch('pathlib.Path.read_text', side_effect=PermissionError('read denied')):
            choices = selection.recommend()
            self.assertFalse(choices['ready'])
            self.assertIn('无法读取独立验证算子的 ATK 接口文件', choices['reason'])
            for inputs in ({'source_ids': [self.task], 'slugs': ['holdout']}, {'source_ids': [self.task]}):
                with self.assertRaises(ValueError) as error:
                    self.evo.create(*selection.start_inputs(inputs), self.model, evolution_goal='coverage')
                self.assertEqual(str(error.exception), choices['reason'])

    def test_fixed_operator_history_can_start_precision_evolution(self):
        from rasbot.evolution.selection import Selection
        slug = 'ops-math-v910-aclnnLog1p'
        store = self.runtime.store
        task = store.create('precision', slug, store.get(self.task)['version'])
        store.transition(task, 'queued', 'task_succeeded', {'session_id': 'log1p-history'})
        choices = Selection(self.runtime).recommend()
        self.assertNotIn(slug, choices['pool'])
        selection = Selection(self.runtime)
        with patch('rasbot.precision.selection.choice', side_effect=AssertionError('unexpected draw')):
            sources, slugs = selection.start_inputs({'source_ids': [task], 'slugs': ['holdout']})
            with self.assertRaisesRegex(ValueError, '不能与所选历史任务'):
                self.evo.create(*selection.start_inputs({'source_ids': [task], 'slugs': [slug]}),
                                self.model, evolution_goal='coverage')
        run = self.evo.create(sources, slugs, self.model, evolution_goal='coverage')
        self.assertEqual(run['slugs'], [slug, 'ops-nn-v910-aclnnScatterAdd', 'holdout'])

    def test_precision_requires_selected_history(self):
        with self.assertRaisesRegex(ValueError, '已结束'):
            self.evo.create([], ['holdout'], self.model, evolution_goal='Improve diagnostic coverage')

    def test_explicit_task_binds_only_selected_live_and_frozen_interfaces(self):
        from rasbot.evolution.selection import Selection
        from rasbot.precision.benchmark import catalog
        self.independent_task('unused')
        bound = []
        derive = catalog.derive

        def observe(folder, profile):
            bound.append(folder)
            if folder.name == 'unused':
                raise PermissionError('unreadable unselected interface')
            return derive(folder, profile)

        with patch.object(catalog, 'derive', side_effect=observe):
            selection = Selection(self.runtime)
            # Omitted history defaults to the latest eligible source without drawing an operator.
            run = self.evo.create(*selection.start_inputs({'slugs': ['holdout']}), self.model,
                                  evolution_goal='coverage')
        self.assertEqual([p.name for p in bound], ['holdout', 'holdout'])
        self.assertTrue(bound[0].samefile(self.repo / 'tasks' / 'holdout'))
        self.assertIn('fixed', bound[1].parts)
        self.assertTrue(run['benchmark']['tasks'][-1]['semantic_points'])

    def test_independent_selection_rejects_conflicts_and_preserves_order(self):
        from rasbot.precision.evaluation import protocol

        for slug in ('second-diagnosis', 'second-holdout'):
            (self.repo / 'tasks' / slug).mkdir()
            (self.repo / 'prompts' / (slug + '.md')).write_text(slug)
        store = self.runtime.store
        second = store.create('precision', 'second-diagnosis', store.get(self.task)['version'])
        store.transition(second, 'queued', 'task_succeeded', {'session_id': 'second-session'})
        selected = ['second-holdout', 'holdout']
        self.independent_task('second-holdout')
        with self.assertRaisesRegex(ValueError, '不能与所选历史任务'):
            self.evo.create([self.task, second], ['second-diagnosis', 'holdout'], self.model, evolution_goal='coverage')
        self.assertEqual(self.evo.list(), [])
        created = self.evo.create([self.task, second], selected, self.model, evolution_goal='coverage')
        run = self.evo.get(created['id'])
        self.assertEqual(run['slugs'], ['ops-math-v910-aclnnLog1p', 'ops-nn-v910-aclnnScatterAdd', 'second-holdout', 'holdout'])
        self.assertEqual(run['independent_slugs'], ['second-holdout', 'holdout'])
        from rasbot.precision.benchmark import scoring
        with patch.object(scoring, 'evaluate') as score:
            protocol.score(run)
            score.assert_called_once_with(run['trials'], run['benchmark'])

    def create(self):
        run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve diagnostic coverage')
        run.update(state='planned', stage='development')
        return self.evo.save(run)


    def deliver_candidate(self, run):
        from rasbot.source_package import hashes
        run=self.evo.tick(run['id'])
        run=self.evo.tick(run['id'])
        dev=run['development']
        (Path(dev['package'])/'scripts/generation/helper.py').write_text('print(2)')
        files=self.runtime.registry.get('precision').collect_development(dev)
        result={'status':'completed','improvements':[dict(title='Helper',before='Original',after='Print 2')],
                'review':{'status':'passed','findings':'checked','version':version_from_hashes(hashes(files))}}
        self.client.session_context.return_value=[{'type':'assistant','content':[{'type':'tool','name':'Task','toolCallId':'task-1','state':{'status':'completed'}},{'type':'text','text':json.dumps(result)}]}, {'type':'idle','outcome':'succeeded'}]
        frozen = self.evo.tick(run['id'])
        self.assertEqual(frozen['state'], 'evaluating')
        self.assertEqual(frozen['trials'], [])
        return self.evo.tick(run['id'])

    def test_candidate_is_immutable_child_without_diagnostic_scores(self):
        r = self.deliver_candidate(self.create())
        self.assertEqual(len(r['trials']), 1)
        with self.runtime.store.connect() as c:
            child = c.execute('SELECT parent FROM versions WHERE id=?', (r['candidate'],)).fetchone()
        baseline = self.runtime.store.versions.load(r['baseline'])
        self.assertEqual(child[0], r['baseline'])
        candidate = self.runtime.store.versions.load(r['candidate'])
        self.assertNotEqual(candidate['execution_files'], baseline['execution_files'])
        self.assertEqual(dict(candidate, execution_files=baseline['execution_files']), baseline)
        self.assertNotIn('meta_evaluation', candidate)
        prompt = self.client.send_prompt.call_args.args[1]
        self.assertTrue(candidate['execution_files'])
        self.assertNotIn('You plan AI reliability experiments.', prompt)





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

    def test_evaluator_snapshot_survives_controller_restart(self):
        created = self.create()
        r = Evolution(self.runtime, self.evo.engine).get(created['id'])
        self.assertEqual(r['evaluator_id'], created['evaluator_id'])
        snapshot = Path(r['root']) / 'evaluator-snapshot'
        for relative in ('evolution/runner.py', 'evolution/trials.py', 'task_management/service.py',
                         'task_management/lifecycle.py', 'precision/execution/driver.py', 'precision/execution/workflow.py',
                         'task_management/sessions.py', 'task_management/analysis.py',
                         'engines/contract.py', 'engines/acp_client.py', 'engines/models.py', 'precision/evaluation/verification.py',
                         f"engines/{r['engine_id']}.py"):
            self.assertTrue((snapshot / relative).is_file(), relative)

    def test_only_evolution_task_dependencies_can_invalidate_selected_tasks(self):
        import inspect
        from rasbot.evolution import runner
        from rasbot.precision.evaluation import protocol
        source = Path(runner.__file__).resolve().parents[1]
        package = self.repo.parent / 'package'
        shutil.copytree(source, package,
                        ignore=shutil.ignore_patterns('__pycache__', '*.html'))
        with patch.object(runner, '__file__', str(package / 'evolution/runner.py')):
            run = self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve diagnostic coverage')
        (package / 'evolution/selection.py').write_text('# changed task recommendation')
        self.assertTrue(self.evo.unchanged(run))
        started = self.deliver_candidate(run)
        self.assertEqual(len(started['trials']), 1)
        for function in (protocol.pool, protocol.recommend):
            with self.subTest(function=function.__name__):
                relative = Path(inspect.getfile(function)).resolve().relative_to(source)
                with (package / relative).open('a', encoding='utf-8') as module:
                    module.write('\n# Changed display logic\n')
                current = self.evo.tick(run['id'])
                self.assertEqual(current['state'], 'native_cell')
                self.assertEqual(current['trials'], started['trials'])
        (package / 'precision/benchmark/observations.py').write_text('# changed benchmark')
        stopped = self.evo.tick(run['id'])
        self.assertEqual(stopped['state'], 'inconclusive')
        self.assertEqual(stopped['reason'], 'Pinned evaluator or task assets changed')

    def test_invalid_evaluator_declaration_creates_no_snapshot(self):
        from rasbot.precision.evaluation import protocol
        absolute = Path(protocol.__file__).resolve().as_posix()
        for name in ('precision/../agents.py', absolute):
            with self.subTest(name=name), patch.object(protocol, 'evaluator_modules', (name,)):
                with self.assertRaisesRegex(ValueError, 'Invalid evaluator module path'):
                    self.evo.create([self.task], ['holdout'], self.model, evolution_goal='Improve diagnostic coverage')
        self.assertEqual(self.evo.list(), [])
        self.assertFalse(list((self.runtime.store.root / 'evolution').glob('*/evaluator-snapshot')))

    def test_integrity_failure_stops_active_trial(self):
        r = self.deliver_candidate(self.create())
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


    def test_rejects_unresolved_model_and_duplicate_operators(self):
        self.client.current_model = Mock(side_effect=ValueError('无法确定执行引擎当前使用的模型'))
        with self.assertRaises(ValueError): self.evo.create([self.task], ['holdout'], evolution_goal='Improve diagnostic coverage')
        with self.assertRaisesRegex(ValueError, '独立验证算子'):
            self.evo.create([self.task], ['sample', 'sample'], self.model, evolution_goal='Improve diagnostic coverage')




    def test_trial_and_owner_commit_together_or_neither_is_dispatched(self):
        import sqlite3
        run = self.create()
        with self.runtime.store.connect() as db:
            db.execute("""CREATE TRIGGER fail_trial BEFORE UPDATE ON evolution_runs
                          WHEN json_extract(NEW.body, '$.state') = 'native_cell'
                          BEGIN SELECT RAISE(ABORT, 'parent write failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'parent write failed'):
            self.deliver_candidate(run)
        self.assertEqual(self.evo.get(run['id'])['trials'], [])
        with self.runtime.store.connect() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM task_workflows WHERE json_extract(body,'$.experiment_id')=?", (run['id'],)
            ).fetchone())
            db.execute("DROP TRIGGER fail_trial")
        retried = self.evo.tick(run['id'])
        self.assertEqual(len(retried['trials']), 1)
        self.assertEqual(self.evo.cancel(run['id'])['state'], 'cancelled')
        self.assertEqual(self.runtime.store.get(retried['trials'][0]['task_id'])['state'], 'cancelled')

    def test_cancellation_recovers_a_child_missing_from_parent_record(self):
        run = self.deliver_candidate(self.create())
        task_id = run['trials'][0]['task_id']
        run.update(state='evaluating', trials=[])
        self.evo.save(run)
        cancelled = self.evo.cancel(run['id'])
        self.assertEqual(cancelled['state'], 'cancelled')
        self.assertEqual([t['task_id'] for t in cancelled['trials']], [task_id])
        self.assertEqual(self.runtime.store.get(task_id)['state'], 'cancelled')

    def test_cancel_waits_for_engine_terminal_state(self):
        r = self.deliver_candidate(self.create())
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
        from rasbot.precision.hardware.environment import Environment
        environment = Environment(self.runtime, self.evo.engine)
        configure_queue(environment.root)
        r=self.create()
        r['agent_id']='other'
        self.evo.save(r)
        environment.check_queue_change()
        current=self.create()
        with self.assertRaisesRegex(ValueError, '当前 Agent'):
            self.create()
        self.assertEqual(self.evo.page()['active_agents'], ['other','precision'])
        current['state']='cancelling'; self.evo.save(current)
        with self.assertRaisesRegex(ValueError, '精度任务或演进'):
            environment.check_queue_change()
        self.assertIn('precision',self.evo.page()['active_agents'])
        current['state']='cancelled'; self.evo.save(current)
        environment.check_queue_change()
        self.assertEqual(self.evo.page()['active_agents'], ['other'])
        self.create()

    def test_activity_is_not_limited_to_current_history_page(self):
        active=self.create()
        with self.runtime.store.connect() as c:
            for i in range(6):
                c.execute('INSERT INTO evolution_runs VALUES(?,?,?)',('terminal'+str(i),json.dumps({'id':str(i),'agent_id':'other','state':'not_qualified'}),'9999'+str(i)))
        page=self.evo.page()
        self.assertNotIn(active['id'],[r['id'] for r in page['runs']])
        self.assertEqual(page['active_agents'],['precision'])
