import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import test_evolution
from rasbot.precision.development.sources import collect
from rasbot.evolution.runner import Evolution


class DevelopmentTests(unittest.TestCase):
    setUp = test_evolution.EvolutionTests.setUp

    def ready(self):
        run = self.evo.create([], ['sample', 'holdout'], self.model, development=True, evolution_goal='Improve diagnostic coverage')
        def prepare(runtime, slug, target, files, **kwargs):
            workspace = target / 'workspace'; (workspace / '01_generate/src').mkdir(parents=True)
            (workspace / '01_generate/src/kernel.cpp').write_text('protected')
            return str(workspace), {}
        with patch('rasbot.precision.development.toolchain.prepare', side_effect=prepare):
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
        with patch('rasbot.precision.development.acceptance.check', return_value={'passed': True}):
            run = restarted.tick(run['id'])
            self.assertEqual(run['state'], 'development_ready')
            run = restarted.tick(run['id'])
            self.assertEqual(run['development']['episodes'][-1]['role'], 'checker')
            self.client.session_context.return_value = [
                {'type':'assistant','content':[
                    {'type':'tool','name':'shell','state':{'status':'completed'}},
                    {'type':'text','text':json.dumps({'passed': True, 'findings':'本地检查通过'})}]},
                {'type':'idle','outcome':'succeeded'}]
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
        with patch('rasbot.precision.development.acceptance.check', return_value={'passed': True}):
            run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'rejected')
        self.assertNotIn('candidate', run)
        self.assertEqual(run['trials'], [])

    def test_protected_task_change_rejects_freeze(self):
        from rasbot.evolution.experience import Experience
        run = self.evo.tick(self.ready()['id'])
        run['trials'].append({'role': 'baseline', 'task_id': self.task, 'slug': 'sample'})
        self.evo.save(run)
        self.idle()
        (Path(run['development']['workspace'])/'01_generate/src/kernel.cpp').write_text('changed')
        run=self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'failed')
        archived = Experience(self.runtime.store).list('precision')[0]
        self.assertEqual(archived['failure_stage'], 'development')
        self.assertEqual(archived['failure_code'], 'protected_assets_changed')
        self.assertEqual(archived['diagnostic']['reason'], 'Protected task assets changed')
        self.assertEqual(run['development']['check']['validation']['asset_changes']['modified'], ['01_generate/src/kernel.cpp'])

    def test_no_tool_trial_cannot_freeze(self):
        run=self.evo.tick(self.ready()['id']); self.idle(False)
        self.assertEqual(self.evo.tick(run['id'])['state'],'failed')

    def test_elapsed_time_does_not_stop_development(self):
        run=self.evo.tick(self.ready()['id']); self.idle()
        run['development']['started']='2000-01-01T00:00:00+00:00';self.evo.save(run)
        result=self.evo.tick(run['id'])
        self.assertEqual(result['state'],'rejected')
        self.client.interrupt_session.assert_not_called()

    def test_unknown_request_not_replayed(self):
        run=self.ready();self.client.send_prompt.side_effect = RuntimeError('response lost')
        with self.assertRaises(RuntimeError):self.evo.tick(run['id'])
        count=self.client.send_prompt.call_count
        self.assertEqual(self.evo.tick(run['id'])['state'],'development_unknown')
        self.assertEqual(self.client.send_prompt.call_count,count)
        self.client.prompt_status.assert_called_once()

    def test_deleted_disallowed_and_invalid_sources_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);(root/'scripts/generation').mkdir(parents=True)
            with self.assertRaises(ValueError):collect(root,['scripts/base.py'], {})
            (root/'scripts/base.py').write_text('def broken(')
            with self.assertRaises(ValueError):collect(root,[], {})
            (root/'scripts/base.py').write_text('print(1)')
            (root/'scripts/create_workspace.py').write_text('print(1)')
            with self.assertRaises(ValueError):collect(root,[], {})

    def test_relay_keeps_budget_and_is_bounded(self):
        run = self.evo.tick(self.ready()['id']); self.idle()
        started = run['development']['started']
        with patch('rasbot.precision.development.acceptance.check', return_value={'passed': False}):
            for index in range(3):
                run = self.evo.tick(run['id'])
                self.assertEqual(run['development']['started'], started)
                self.assertEqual(run['trials'], [])
                if index < 2:
                    self.assertEqual(run['state'], 'development_ready')
                    run = self.evo.tick(run['id'])
            self.assertEqual(run['state'], 'development_paused')
            self.assertEqual(len(run['development']['episodes']), 3)

    def test_checkpoint_tampering_blocks_new_session(self):
        run = self.evo.tick(self.ready()['id']); self.idle()
        with patch('rasbot.precision.development.acceptance.check', return_value={'passed': False}):
            run = self.evo.tick(run['id'])
        (Path(run['development']['package'])/'scripts/generation/helper.py').write_text('print(99)')
        count = len(self.client.method_calls)
        self.assertEqual(self.evo.tick(run['id'])['state'], 'failed')
        self.assertEqual(len(self.client.method_calls), count)


class IndependentRoleTests(unittest.TestCase):
    setUp = DevelopmentTests.setUp
    ready = DevelopmentTests.ready
    idle = DevelopmentTests.idle
    def checker_ready(self):
        run = self.ready()
        run['evolution_goal'] = '减少规则格式错误'
        self.evo.save(run)
        run = self.evo.tick(run['id'])
        self.assertIn(run['evolution_goal'], self.client.send_prompt.call_args.args[1])
        (Path(run['development']['package'])/'scripts/generation/helper.py').write_text('print(2)')
        self.idle()
        with patch('rasbot.precision.development.acceptance.check', return_value={'passed': True}):
            run = self.evo.tick(run['id'])
        return self.evo.tick(run['id'])

    def test_checker_failure_returns_to_developer_with_goal_and_feedback(self):
        run = self.checker_ready()
        self.assertIn('独立本地检查智能体', self.client.send_prompt.call_args.args[1])
        self.client.session_context.return_value = [
            {'type':'assistant','content':[
                {'type':'tool','name':'shell','state':{'status':'completed'}},
                {'type':'text','text':json.dumps({'passed':False,'findings':'边界输入失败'})}]},
            {'type':'idle','outcome':'succeeded'}]
        run = self.evo.tick(run['id'])
        self.assertNotIn('candidate', run)
        self.assertEqual(run['development']['role'], 'developer')
        run = self.evo.tick(run['id'])
        prompt = self.client.send_prompt.call_args.args[1]
        self.assertIn('边界输入失败', prompt)
        self.assertIn('减少规则格式错误', prompt)
        self.assertEqual([e['role'] for e in run['development']['episodes']], ['developer','checker','developer'])

    def test_checker_cannot_change_candidate(self):
        run = self.checker_ready()
        (Path(run['development']['package'])/'scripts/generation/helper.py').write_text('print(3)')
        self.idle()
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'failed')
        self.assertIn('changed candidate', run['reason'])
        self.assertNotIn('candidate', run)

    def test_missing_goal_is_rejected(self):
        with self.assertRaisesRegex(ValueError, '请填写改进目标'):
            self.evo.create([], ['sample', 'holdout'], self.model, development=True)

    def test_goal_validation_precedes_creation(self):
        for goal in (None, {}, '', '   ', '\n\t', 'x'*4001):
            with self.assertRaises(ValueError):
                self.evo.create([], ['sample','holdout'], self.model, development=True, evolution_goal=goal)

    def test_goal_is_persisted_and_sent_to_developer(self):
        run = self.evo.create([], ['sample', 'holdout'], self.model,
                              development=True, evolution_goal='  改善边界覆盖  ')
        self.assertEqual(self.evo.get(run['id'])['evolution_goal'], '改善边界覆盖')
        def prepare(runtime, slug, target, files, **kwargs):
            workspace = target / 'workspace'
            (workspace / '01_generate/src').mkdir(parents=True)
            (workspace / '01_generate/src/kernel.cpp').write_text('protected')
            return str(workspace), {}
        with patch('rasbot.precision.development.toolchain.prepare', side_effect=prepare):
            test_evolution.EvolutionTests.proposal(self, run)
        prompts = [call.args[1] for call in self.client.send_prompt.call_args_list]
        self.assertTrue(any('候选开发智能体（方案阶段）' in text and '改善边界覆盖' in text for text in prompts))

    def test_goal_role_contract_is_frozen(self):
        run = self.ready()
        frozen = Path(run['root']) / 'evaluator-snapshot/evolution/roles.py'
        self.assertTrue(frozen.is_file())

    def test_checker_receives_trusted_baseline(self):
        run = self.evo.tick(self.ready()['id'])
        dev = run['development']
        Path(dev['baseline_sources']).write_text('{}')
        (Path(dev['package'])/'scripts/generation/helper.py').write_text('print(2)')
        self.idle()
        with patch('rasbot.precision.development.acceptance.check', return_value={'passed':True}):
            run = self.evo.tick(run['id'])
        run = self.evo.tick(run['id'])
        baseline = json.loads(Path(dev['baseline_sources']).read_text(encoding='utf-8'))
        self.assertIn('scripts/generation/helper.py', baseline)

    def test_acceptance_cannot_change_reviewed_source(self):
        run = self.checker_ready()
        self.client.session_context.return_value = [
            {'type':'assistant','content':[
                {'type':'tool','name':'shell','state':{'status':'completed'}},
                {'type':'text','text':json.dumps({'passed':True,'findings':'检查通过'})}]},
            {'type':'idle','outcome':'succeeded'}]
        def mutate(*args):
            (Path(run['development']['package'])/'scripts/generation/helper.py').write_text('print(99)')
            return {'passed':True}
        with patch('rasbot.precision.development.acceptance.check', side_effect=mutate):
            result = self.evo.tick(run['id'])
        self.assertEqual(result['state'], 'failed')
        self.assertNotIn('candidate', result)

    def test_elapsed_ready_can_open_another_session(self):
        run = self.checker_ready()
        run['state'] = 'development_ready'
        run['development']['started'] = '2000-01-01T00:00:00+00:00'
        self.evo.save(run)
        self.idle()
        count = self.client.open_session.call_count
        result = self.evo.tick(run['id'])
        self.assertEqual(result['state'], 'developing')
        self.assertEqual(self.client.open_session.call_count, count + 1)

    def test_context_failure_does_not_invent_timeout(self):
        from rasbot.evolution.development import tick
        run = self.checker_ready()
        run['development']['started'] = '2000-01-01T00:00:00+00:00'
        self.client.session_context.side_effect = OSError('unavailable')
        with patch.object(self.evo, 'stop_inconclusive', return_value={'state':'cancelling'}) as stop:
            with self.assertRaises(OSError):
                tick(self.evo, run)
        stop.assert_not_called()

    def test_unsuccessful_episode_keeps_report_for_repair(self):
        run = self.evo.tick(self.ready()['id'])
        self.client.session_context.return_value = [
            {'type':'assistant','content':[
                {'type':'text','text':'本地检查遇到具体错误 example-error'},
                {'type':'tool','name':'shell','state':{'status':'completed'}}]},
            {'type':'idle','outcome':'failed'}]
        run = self.evo.tick(run['id'])
        episode = run['development']['episodes'][-1]
        self.assertIn('example-error', episode.get('developer_report', ''))
        run = self.evo.tick(run['id'])
        self.assertIn('example-error', self.client.send_prompt.call_args.args[1])

    def report(self, value, tools=True):
        parts = ([{'type':'tool','name':'read','state':{'status':'completed','kind':'read'}}] if tools else [])
        parts.append({'type':'text','text':json.dumps(value)})
        self.client.session_context.return_value = [{'type':'assistant','content':parts},{'type':'idle','outcome':'succeeded'}]

    def test_blocked_review_pauses_and_can_resume(self):
        run = self.checker_ready()
        self.report({'status':'blocked','findings':'依赖不可用'}, tools=False)
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_paused')
        self.assertNotIn('candidate', run)
        run = self.evo.resume(run['id'])
        self.assertEqual(run['development']['role'], 'checker')
        self.assertEqual(run['state'], 'development_ready')
        self.assertEqual(self.evo.tick(run['id'])['state'], 'developing')

    def test_review_plan_defect_returns_to_same_developer(self):
        run = self.checker_ready()
        developer = run['development']['developer_session_id']
        self.report({'status':'defect','target':'plan','findings':'原方案假设错误'})
        run = self.evo.tick(run['id'])
        self.assertEqual(run['development']['role'], 'developer')
        count = self.client.open_session.call_count
        run = self.evo.tick(run['id'])
        self.assertEqual(run['session_id'], developer)
        self.assertEqual(self.client.open_session.call_count, count)
        self.assertIn('原方案假设错误', self.client.send_prompt.call_args.args[1])
        self.assertIn('本会话内修订', self.client.send_prompt.call_args.args[1])
        self.assertNotIn('candidate', run)

    def test_planning_and_implementation_share_session(self):
        run = self.ready()
        session = run['session_id']
        count = self.client.open_session.call_count
        run = self.evo.tick(run['id'])
        self.assertEqual(run['session_id'], session)
        self.assertEqual(self.client.open_session.call_count, count)
        self.client.set_tool_policy.assert_called_with(session, None)

    def test_developer_can_request_plan_revision(self):
        run = self.evo.tick(self.ready()['id'])
        self.report({'action':'revise_plan','reason':'现有证据不支持原假设'})
        run = self.evo.tick(run['id'])
        self.assertEqual(run['development']['role'], 'developer')
        self.assertEqual(run['state'], 'development_ready')

    def test_progress_allows_more_than_three_development_sessions(self):
        from rasbot.evolution.development import relay
        run = self.evo.tick(self.ready()['id'])
        for index in range(5):
            (Path(run['development']['package'])/'scripts/generation/helper.py').write_text(f'print({index})')
            self.assertTrue(relay(self.evo, run, 'check failed'))
            self.assertEqual(run['state'], 'development_ready')
            run = self.evo.tick(run['id'])
        self.assertGreater(len(run['development']['episodes']), 3)

    def test_blocked_acceptance_resume_uses_latest_candidate(self):
        from rasbot.evolution.development import relay
        run = self.evo.tick(self.ready()['id'])
        relay(self.evo, run, 'previous failure')
        run = self.evo.tick(run['id'])
        (Path(run['development']['package'])/'scripts/generation/helper.py').write_text('print(123)')
        self.idle()
        with patch('rasbot.precision.development.acceptance.check', return_value={'passed':False,'reason':'budget_exhausted'}):
            run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_paused')
        self.evo.resume(run['id'])
        self.assertEqual(self.evo.tick(run['id'])['state'], 'developing')

    def test_checker_engine_failure_preserves_review_role(self):
        run = self.checker_ready()
        self.client.session_context.return_value = [{'type':'idle','outcome':'failed'}]
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_paused')
        self.assertEqual(run['development']['role'], 'checker')
        self.assertNotIn('candidate', run)

    def test_unknown_checker_outcome_cannot_be_resumed_as_new_work(self):
        run = self.checker_ready()
        self.client.session_context.return_value = [{'type':'idle','outcome':'unknown'}]
        run = self.evo.tick(run['id'])
        self.assertEqual(run['state'], 'development_unknown')
        with self.assertRaises(ValueError):
            self.evo.resume(run['id'])
