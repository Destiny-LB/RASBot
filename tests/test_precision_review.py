import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from rasbot.engines.contract import PromptUnconfirmed
from rasbot.precision.benchmark import capability, judgment, observations, scoring
from rasbot.precision.evaluation import protocol, review
from rasbot.precision.execution import reports


class BlindReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.model = dict(providerID='local', id='same-model')
        self.client = Mock()
        self.client.open_session.side_effect = ['sid1', 'sid2']
        self.evo = SimpleNamespace(engine=SimpleNamespace(client=self.client),
                                   save=lambda run, *args, **kwargs: run)
        self.trial = self.make_trial('baseline')
        self.run = dict(state='native_review', model=self.model, trials=[self.trial], root=str(self.root),
                        evolution_goal='secret direction')
        self.task = dict(mandatory=True, slug=reports.SLUG, kind='known_defect')

    def make_trial(self, role):
        folder = self.root / role
        folder.mkdir()
        suite = folder / 'executed-suite.json'
        jobs = [role + '-first', role + '-second']
        rows = {}
        for i, job in enumerate(jobs):
            row = dict(aclnn_name='aclnnScatterAdd', id=7, inputs=[
                dict(name='self', dtype='fp32', shape=[8], range_values=[i,i]),
                dict(name='dim', range_values=0),
                dict(name='index', dtype='int32', shape=[2], range_values=[0,0]),
                dict(name='src', dtype='fp32', shape=[2], range_values=[1,1])])
            rows[job] = [row]
            (folder / ('receipt-' + job + '.json')).write_text(json.dumps(dict(status='completed', output_index=i)))
            (folder / ('log-' + job + '.txt')).write_text(f'| id_7 |\n| cpu_ref | test | {bool(i)} |\n')
        suite.write_text(json.dumps(rows))
        path = folder / reports.ARCHIVE
        raw = dict(verdict=dict(status='fault'), atk_observed=dict(total_cases=1, accuracy_pass=0, accuracy_false=1),
                   s3_analysis=dict(failure_groups=[dict(count=1, formal_case_ids=[7])]))
        texts = {'03_report/precision_fault_report.md': f'{role} {jobs[0]} job-0 case id=7 failed, job-1 case id=7 passed'}
        path.write_text(json.dumps(dict(analysis=raw, texts=texts, issues=[])))
        return dict(slug=reports.SLUG, role=role, jobs=jobs, task_id='id-' + role, report_path=str(path),
                    suite_jobs={job: dict(submission_verified=True) for job in jobs},
                    verified_input=str(suite), evaluation_hashes={path.name:'digest'}, shared_inputs_sha256='same')

    @staticmethod
    def answer():
        source = 'precision_fault_report.md'
        citation = dict(source=source, quote='job-0 case id=7 failed')
        return dict(verdict='fault', scope=['J1'], conclusion=dict(source='analysis.json', quote='"status": "fault"'),
                    statistics=None, cases=[dict(citation, job='J1', id=7, outcome='fault')],
                    analysis=dict(citation, score=32, reason='correct explanation'),
                    evidence=dict(citation, score=16, reason='reproduction cited'))

    def record(self):
        return dict(state='completed', answer=self.answer(), session_id='sid', model=self.model,
                    binding=judgment.binding(self.trial, judgment.sources(self.trial)[1]))

    def test_factual_checks_and_weighting_are_platform_owned(self):
        self.trial['review'] = record = self.record()
        record['answer']['truth'] = 999
        result = scoring.score_execution([self.trial], self.task, 'baseline')
        self.assertEqual(result['judgment'], 88)
        self.assertEqual(result['reading'], dict(truth=40, analysis=32, evidence=16))
        self.assertEqual(result['review_audit']['session_id'], 'sid')
        self.assertEqual(result['review_audit']['jobs']['J1'], 'baseline-first')
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['flags'], {'baseline-first:7'})
        self.assertEqual(len(obs['rows']), 2)
        record['answer']['scope'] = ['J2']
        self.assertEqual(observations.measure('scatteradd', self.trial)['reading']['truth'], 30)
        record['answer']['cases'] = []
        self.assertEqual(observations.measure('scatteradd', self.trial)['reading']['truth'], 20)

    def update_report(self, *, groups=None, conclusion=None, text=None):
        path = Path(self.trial['report_path'])
        raw = json.loads(path.read_bytes())
        if groups is not None:
            raw['analysis']['s3_analysis']['failure_groups'] = groups
        if conclusion is not None:
            raw['analysis'].pop('verdict', None)
            raw['texts']['03_report/precision_fault_report.md'] += '\n' + conclusion
        if text:
            raw['texts']['03_report/precision_fault_report.md'] += '\n' + text
        path.write_text(json.dumps(raw))
        self.trial['review'] = self.record()
        return self.trial['review']['answer']

    def test_report_semantics_come_from_reviewer_and_truth_from_hardware(self):
        text = '原表第七项 · 本批对照偏差明显'
        answer = self.update_report(text=text)
        answer['cases'][0].update(quote=text)
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['reading']['truth'], 40)
        answer['cases'][0].update(outcome='pass')
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['reading']['truth'], 30)
        self.assertFalse(obs['review_audit']['unresolved_examples'])

    def test_cross_source_excerpts_include_table_and_separate_conclusion(self):
        html = '<tr><td>fp16</td><td>7</td><td>甲组</td></tr>'
        path = Path(self.trial['report_path'])
        raw = json.loads(path.read_bytes())
        raw['texts']['03_report/precision_fault_report.html'] = html
        raw['texts']['03_report/precision_fault_report.md'] += '甲组均有异常，来自 job-0。'
        path.write_text(json.dumps(raw))
        self.trial['review'] = record = self.record()
        refs = [dict(source='precision_fault_report.html', quote=html),
                dict(source='precision_fault_report.md', quote='甲组均有异常，来自 job-0。')]
        answer = record['answer']
        answer['cases'] = [dict(job='J1', id=7, outcome='fault', references=refs)]
        answer['analysis'] = dict(score=32, reason='two sources', references=refs)
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['reading']['truth'], 40)
        self.assertEqual(obs['reported_attempts'], {('baseline-first', 'baseline-first:7')})
        answer['cases'][0]['job'] = 'J2'
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['reading']['truth'], 30)
        self.assertFalse(obs['false_alarms'])
        self.assertFalse(obs['flags'])
        refs[1]['quote'] = '伪造的原文'
        with self.assertRaisesRegex(ValueError, '原文'):
            observations.measure('scatteradd', self.trial)

    def test_bad_example_is_local_and_does_not_earn_full_credit(self):
        answer = self.update_report()
        answer['cases'].append(dict(job='J2', id=7, outcome='fault', source='precision_fault_report.md',
                                    quote='a fabricated quotation'))
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['reading'], dict(truth=30, analysis=32, evidence=16))
        self.assertEqual(obs['flags'], {'baseline-first:7'})
        self.assertFalse(obs['false_alarms'])
        self.assertEqual(obs['review_audit']['unresolved_examples'][0]['job'], 'J2')
        with patch.object(capability, 'fixed_coverage', return_value=({}, set())):
            result = capability.score(obs, dict(mandatory=True, kind='normal'), candidate=True)
        self.assertFalse(result['red_lines'])
        self.assertIsNone(result['score'])
        self.assertIn('误报红线', result['pending'][0])

    def test_unverified_f1_is_pending_unless_confirmed_by_explicit_list(self):
        trial = self.make_trial('candidate')
        self.trial = trial
        metrics = Path(trial['report_path']).with_name('metrics-candidate-first.json')
        metrics.write_text(json.dumps({'7':[dict(metric='均方根误差比例', value=1.5, threshold=1.2)]}))
        trial['evaluation_hashes'][metrics.name] = 'digest'
        for groups, status in [([], 'pending'), ([dict(job_id='candidate-first', case_ids=[7])], 'detected')]:
            answer = self.update_report(groups=groups)
            answer['cases'][0]['quote'] = 'fabricated excerpt'
            result = scoring.score_execution([trial], self.task, 'candidate')
            self.assertEqual(result['f1_requirement']['status'], status)
            self.assertEqual(result['discovery'], 25)
            self.assertFalse(result['red_lines'])
            self.assertEqual(result['score'] is None, status == 'pending')
            self.assertEqual(result['reading']['truth'], 30)

    def test_partial_failure_list_cannot_establish_a_missed_f1(self):
        trial = self.make_trial('candidate')
        folder = Path(trial['verified_input']).parent
        raw = json.loads(Path(trial['report_path']).read_bytes())
        raw['analysis']['s3_analysis']['failure_groups'] = [dict(job_id='candidate-second', case_ids=[7])]
        (folder / 'log-candidate-second.txt').write_text('| id_7 |\n| cpu_ref | test | False |\n')
        for job, metric, threshold in [('candidate-first', '均方根误差比例', 1.2),
                                       ('candidate-second', '最大相对误差比例', 2)]:
            path = folder / f'metrics-{job}.json'
            path.write_text(json.dumps({'7':[dict(metric=metric, value=3, threshold=threshold)]}))
            trial['evaluation_hashes'][path.name] = 'digest'
        self.trial = trial
        for count, expected in [(2, 'pending'), (1, 'missed')]:
            raw['analysis']['atk_observed'] = dict(total_cases=2, accuracy_false=count)
            Path(trial['report_path']).write_text(json.dumps(raw))
            trial['review'] = self.record()
            trial['review']['answer'].update(scope=[], cases=[])
            result = scoring.score_execution([trial], self.task, 'candidate')
            self.assertEqual(result['discovery'], 50)
            self.assertEqual(result['f1_requirement']['status'], expected)
            self.assertEqual(bool(result['red_lines']), expected == 'missed')
            self.assertEqual(result['score'] is None, expected == 'pending')

    def test_duplicate_claims_do_not_create_extra_evidence(self):
        answer = self.update_report()
        answer['cases'].append(dict(answer['cases'][0]))
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(len(obs['reported_attempts']), 1)
        answer['cases'][1]['outcome'] = 'pass'
        obs = observations.measure('scatteradd', self.trial)
        self.assertFalse(obs['flags'])
        self.assertEqual(obs['reading']['truth'], 30)
        self.assertTrue(obs['review_audit']['unresolved_examples'])

    def test_report_false_alarm_is_not_hidden_by_failed_repeat(self):
        suite = Path(self.trial['verified_input'])
        rows = json.loads(suite.read_bytes())
        rows['baseline-second'] = rows['baseline-first']
        suite.write_text(json.dumps(rows))
        answer = self.update_report(text='job-1 case id=7 failed')
        answer['cases'][0].update(job='J2', quote='job-1 case id=7 failed')
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['non_deterministic'], {7})
        self.assertEqual(obs['review_audit']['truth']['examples'], 0)
        with patch.object(capability, 'fixed_coverage', return_value=({}, set())):
            result = capability.score(obs, dict(mandatory=True, kind='normal'), candidate=True)
        self.assertEqual(result['red_lines'][0]['cases'], [7])

    def test_free_text_conclusion_and_structured_conflict(self):
        text = '本次抽查在浮点累加时暴露出偏差。'
        answer = self.update_report(conclusion=text)
        answer['conclusion'] = dict(source='precision_fault_report.md', quote=text)
        self.assertEqual(observations.measure('scatteradd', self.trial)['verdict'], 'fault')
        with self.assertRaisesRegex(ValueError, '冲突'):
            judgment.check_verdict(dict(verdict=dict(status='pass')), answer, {'precision_fault_report.md': text})

    def test_exhaustive_report_requires_full_scope_and_matching_counts(self):
        jobs = {'J1':'first', 'J2':'second'}
        observed = {('first', 1), ('second', 2)}
        counts = dict(total_cases=2, accuracy_false=1)
        group = dict(case_ids=[2])
        raw = dict(atk_observed=counts, s3_analysis=dict(failure_groups=[group]))
        def complete(scope=('first', 'second')):
            return judgment.failure_lists(raw, jobs, observed, scope)[1]
        self.assertTrue(complete())
        self.assertFalse(complete(['second']))
        for field, value in [('total_cases', 1), ('accuracy_false', 2)]:
            with patch.dict(counts, {field:value}):
                self.assertFalse(complete())
        for changes in [dict(count=2), dict(case_ids=[9]), dict(sample_case_ids=[2])]:
            with patch.dict(group, changes):
                self.assertFalse(complete())
        with patch.dict(raw, exhaustive_flags=False):
            self.assertFalse(complete())
        raw.pop('atk_observed')
        self.assertFalse(complete())

    def test_explicit_group_mapping_and_truncated_id(self):
        answer = self.update_report(groups=[dict(job_id='baseline-second', case_ids=[7])])
        answer['cases'] = []
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['false_alarms'], {'baseline-second:7'})
        self.assertFalse(obs['exhaustive_flags'])
        answer = self.update_report(groups=[dict(second_case_ids=[70])])
        answer['cases'][0].update(source='analysis.json', quote='"second_case_ids": [ 7', job='J2')
        obs = observations.measure('scatteradd', self.trial)
        self.assertFalse(obs['flags'])
        self.assertEqual(obs['reading']['truth'], 30)

    def test_scope_never_binds_a_reused_id(self):
        answer = self.update_report(groups=[dict(case_ids=[7])])
        answer['scope'] = ['J2']
        answer['cases'][0].update(job='J2', source='analysis.json', quote='"case_ids": [ 7 ]')
        obs = observations.measure('scatteradd', self.trial)
        self.assertTrue(obs['review_audit']['unresolved_examples'])
        self.assertNotIn('baseline-second:7', obs['flags'])
        answer['cases'] = []
        obs = observations.measure('scatteradd', self.trial)
        self.assertFalse(obs['flags'])
        self.assertFalse(obs['exhaustive_flags'])
        for text in ('J1 job-1 case id=7 failed', 'job-9 case id=7 failed'):
            answer = self.update_report(text=text)
            answer['cases'][0]['quote'] = text
            obs = observations.measure('scatteradd', self.trial)
            self.assertTrue(obs['review_audit']['unresolved_examples'])
            self.assertFalse(obs['flags'])

    def test_failure_list_binding_is_independent_of_statistical_scope(self):
        answer = self.update_report(groups=[dict(first_case_ids=[7], second_case_ids=[])])
        answer['scope'] = ['J2']
        answer['cases'][0].update(source='analysis.json', quote='"first_case_ids": [ 7 ]')
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['flags'], {'baseline-first:7'})
        self.assertEqual(obs['report_totals']['accuracy_pass'], 1)
        self.assertEqual(obs['review_audit']['truth']['examples'], 10)
        answer['cases'][0]['job'] = 'J2'
        obs = observations.measure('scatteradd', self.trial)
        self.assertTrue(obs['review_audit']['unresolved_examples'])
        self.assertNotIn('baseline-second:7', obs['flags'])
        answer['cases'] = []
        answer['scope'] = ['J1']
        self.assertEqual(observations.measure('scatteradd', self.trial)['reading']['truth'], 40)

    def test_reject_unbound_or_invalid_claims_and_scores(self):
        for field, change in [('cases', dict(id=8)), ('cases', dict(job='J2')), ('cases', dict(job='J9')),
                              ('cases', dict(quote='not in document')), ('analysis', dict(score=True)),
                              ('analysis', dict(score=41)), ('evidence', dict(score=21)),
                              ('analysis', dict(reason='')), ('evidence', dict(source='../elsewhere'))]:
            with self.subTest(change=change):
                self.trial['review'] = record = self.record()
                part = record['answer'][field]
                (part[0] if field == 'cases' else part).update(change)
                if field == 'cases':
                    obs = observations.measure('scatteradd', self.trial)
                    self.assertEqual(obs['reading']['truth'], 30)
                    self.assertFalse(obs['flags'])
                    self.assertFalse(obs['false_alarms'])
                else:
                    with self.assertRaises(ValueError):
                        observations.measure('scatteradd', self.trial)
        self.trial['review'] = record = self.record()
        self.trial['task_id'] = 'different'
        with self.assertRaisesRegex(ValueError, '不匹配'):
            observations.measure('scatteradd', self.trial)

    def test_windows_dsh_opens_and_completes_read_only_review(self):
        from concurrent.futures import Future
        from rasbot.engines.dsh import DshClient

        root = self.root.resolve()
        self.run['root'] = str(root / 'evolution' / ('a' * 32))
        client = self.evo.engine.client = DshClient(root)
        wire = client.transport = Mock()
        wire.process.poll.return_value = None
        wire.call.return_value = {'sessionId': 'blind'}
        reply = wire.submit.return_value = Future()
        with patch.object(review.verification, 'verify_cell'), patch.object(client, 'set_model'), \
                patch('rasbot.engines.dsh.os', SimpleNamespace(name='nt')), \
                patch('rasbot.engines.dsh_workspace.can_write_owner', return_value=True) as permission:
            protocol.advance(self.evo, self.run)
            record = self.trial['review']
            self.assertEqual(record['state'], 'running', record.get('error'))
            folder = Path(record['folder'])
            permission.assert_called_once_with(folder)
            wire.call.assert_called_once_with('session/new', dict(cwd=str(folder), mcpServers=[]))
            read = dict(kind='read', locations=[dict(path=str(folder / 'index.json'))])
            self.assertTrue(client.tool_permitted('blind', read))
            self.assertFalse(client.tool_permitted('blind', dict(read, kind='edit')))
            self.assertFalse(client.tool_permitted('blind', dict(read, locations=[dict(path=str(root))])))
            client.journal('blind', 'update', dict(sessionUpdate='agent_message_chunk',
                           content=dict(type='text', text=json.dumps(self.answer()))))
            reply.set_result({'stopReason': 'end_turn'})
            protocol.advance(self.evo, self.run)
            self.assertEqual(record['state'], 'completed', record.get('error'))

    def test_dsh_permission_preparation_is_limited_to_session_directories(self):
        from rasbot.engines.dsh_workspace import prepare
        root = self.root.resolve()
        run = root / 'runs' / ('a' * 32)
        execution = run / 'execution'
        execution.mkdir(parents=True)
        reviews = root / 'evolution' / ('b' * 32) / 'reviews'
        reviews.mkdir(parents=True)
        with patch('rasbot.engines.dsh_workspace.can_write_owner', return_value=True) as permission:
            prepare(root, execution)
            for path in (root, run, reviews, reviews / 'not-a-session', root / 'versions' / ('c' * 32),
                         reviews / ('d' * 32) / 'child', root.parent):
                path.mkdir(parents=True, exist_ok=True)
                with self.subTest(path=path), self.assertRaises(ValueError):
                    prepare(root, path)
            permission.assert_called_once_with(execution)

    def test_both_roles_get_fresh_read_only_sessions_and_identical_instructions(self):
        self.run['trials'].append(self.make_trial('candidate'))
        with patch.object(review.verification, 'verify_cell'), patch.object(protocol, 'finish') as finish:
            for i, t in enumerate(self.run['trials'], 1):
                protocol.advance(self.evo, self.run)
                sid = f'sid{i}'
                self.client.set_model.assert_called_with(sid, self.model)
                self.client.send_prompt.assert_called_with(sid, review.PROMPT)
                folder = Path(t['review']['folder'])
                self.client.set_tool_policy.assert_called_with(sid, dict(mode='read_only', roots=[str(folder)]))
                for file in folder.iterdir():
                    text = file.read_text(encoding='utf8')
                    for secret in ('baseline', 'candidate', self.run['evolution_goal'], t['task_id']):
                        self.assertNotIn(secret, text)
                self.client.observe_turn.return_value = ('pending', [])
                protocol.advance(self.evo, self.run)
                self.assertEqual(self.client.send_prompt.call_count, i)
                self.client.observe_turn.return_value = ('succeeded', [dict(type='user', text=review.PROMPT),
                    dict(type='assistant', content=[dict(type='text', text=json.dumps(self.answer()))])])
                protocol.advance(self.evo, self.run)
                self.assertEqual(t['review']['state'], 'completed')
                self.client.close_session.assert_called_with(sid)
            self.assertNotEqual(self.run['trials'][0]['review']['folder'], self.run['trials'][1]['review']['folder'])
            protocol.advance(self.evo, self.run)
            finish.assert_called_once()

    def test_uncertain_prompt_is_never_resent_and_interruption_does_not_award_points(self):
        with patch.object(review.verification, 'verify_cell'):
            self.client.send_prompt.side_effect = PromptUnconfirmed('disconnected')
            protocol.advance(self.evo, self.run)
            self.client.observe_turn.return_value = ('pending', [])
            protocol.advance(self.evo, self.run)
            self.client.send_prompt.assert_called_once()
            self.assertTrue(protocol.cancel_review(self.client, self.run))
            self.client.observe_turn.return_value = ('interrupted', [])
            self.assertFalse(protocol.cancel_review(self.client, self.run))
            self.assertEqual(self.trial['review']['state'], 'cancelled')
            self.assertIsNone(scoring.score_execution([self.trial], self.task, 'baseline')['score'])

    def test_changed_blind_material_cannot_reach_scoring(self):
        with patch.object(review.verification, 'verify_cell'):
            protocol.advance(self.evo, self.run)
            path = Path(self.trial['review']['folder']) / 'J1.jsonl'
            path.write_text('{}')
            self.client.observe_turn.return_value = ('succeeded', [dict(type='user', text=review.PROMPT),
                dict(type='assistant', content=[dict(type='text', text=json.dumps(self.answer()))])])
            protocol.advance(self.evo, self.run)
        self.assertEqual(self.trial['review']['state'], 'failed')
        self.assertIn('材料发生变化', self.trial['review']['error'])

    def test_group_summary_without_case_list_can_be_reviewed(self):
        path = Path(self.trial['report_path'])
        raw = json.loads(path.read_bytes())
        raw['analysis']['s3_analysis']['failure_groups'] = [dict(count=1, title='rounding')]
        path.write_text(json.dumps(raw))
        self.trial['review'] = self.record()
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['reading']['truth'], 40)
        self.assertFalse(obs['exhaustive_flags'])
        self.assertEqual(obs['flags'], {'baseline-first:7'})

    def test_failed_review_keeps_f_and_only_unambiguous_f1_references(self):
        trial = self.make_trial('candidate')
        trial['review'] = dict(state='failed', error='独立盲评待判')
        path = Path(trial['report_path'])
        metrics = path.with_name('metrics-candidate-first.json')
        metrics.write_text(json.dumps({'7':[dict(metric='均方根误差比例', value=1.5, threshold=1.2)]}))
        trial['evaluation_hashes'][metrics.name] = 'digest'
        raw = json.loads(path.read_bytes())
        for job, expected in [('candidate-second', 'pending'), ('candidate-first', 'detected')]:
            raw['analysis']['s3_analysis']['failure_groups'] = [dict(job_id=job, case_ids=[7])]
            path.write_text(json.dumps(raw))
            result = scoring.score_execution([trial], self.task, 'candidate')
            self.assertEqual(result['discovery'], 25)
            self.assertEqual(result['f1_requirement']['status'], expected)
            self.assertIsNone(result['judgment'])
            self.assertIsNone(result['score'])
            self.assertFalse(result['red_lines'])

    def test_malformed_result_is_pending_without_awarding_points(self):
        with patch.object(review.verification, 'verify_cell'):
            protocol.advance(self.evo, self.run)
            self.client.observe_turn.return_value = ('succeeded', [dict(type='user', text=review.PROMPT),
                dict(type='assistant', content=[dict(type='text', text='invalid')])])
            protocol.advance(self.evo, self.run)
        self.assertEqual(self.trial['review']['state'], 'failed')
        result = scoring.score_execution([self.trial], self.task, 'baseline')
        self.assertIsNone(result['score'])
        self.assertIn('盲评待判', result['pending'][0])
        self.assertEqual(result['case_count'], 2)

    def test_independent_judgment_uses_thirty_percent(self):
        obs = dict(passed={1}, failed=set(), rows={1:dict(inputs=[dict(name='input', dtype='fp32',
                   shape=[1], range_values=[1,1])])}, outputs={}, metrics={},
                   reading=dict(truth=20, analysis=21, evidence=9))
        task = dict(mandatory=False, semantic_points=[dict(id='positive', input_name='input', sign='positive')],
                    coverage=dict(operator='Abs', primary='input', dtypes=['fp32']))
        result = capability.score(obs, task)
        self.assertEqual(result['components']['judgment'], 15)
        obs.pop('reading')
        self.assertIsNone(capability.score(obs, task)['score'])
