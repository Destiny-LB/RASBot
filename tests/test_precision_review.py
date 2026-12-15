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

    def test_case_polarity_is_checked_before_scoring_or_red_lines(self):
        for job, text, outcome in [('J2', 'job-1 case id=7 passed', 'fault'),
                                   ('J1', 'job-0 case id=7 failed', 'pass'),
                                   ('J1', 'job-0 case id=7', 'fault'),
                                   ('J1', 'job-0 case id=7 not failed', 'fault'),
                                   ('J1', 'job-0 case id=7 未通过', 'pass'),
                                   ('J1', 'job-0 case id=7, case id=8 failed', 'fault')]:
            with self.subTest(text=text):
                answer = self.update_report(text=text)
                answer['cases'][0].update(job=job, quote=text, outcome=outcome)
                arm = scoring.score_execution([self.trial], self.task, 'baseline')
                self.assertIsNone(arm['score'])
                self.assertTrue(arm['pending'])
                self.assertFalse(arm.get('red_lines'))
        answer = self.update_report(text='job-0 用例7 未通过')
        answer['cases'][0]['quote'] = 'job-0 用例7 未通过'
        self.assertEqual(observations.measure('scatteradd', self.trial)['reading']['truth'], 40)

    def test_html_job_column_and_error_detail_bind_to_same_row(self):
        html = ('<tr><td>Focused (job-0)</td><td><strong>7</strong></td><td>fp16</td>'
                '<td>ERROR: 最大相对误差比例(6.32)超过阈值(2.0)</td></tr>')
        path = Path(self.trial['report_path'])
        raw = json.loads(path.read_bytes())
        raw['texts']['03_report/precision_fault_report.html'] = html
        path.write_text(json.dumps(raw))
        self.trial['review'] = record = self.record()
        claim = record['answer']['cases'][0]
        claim.update(source='precision_fault_report.html', quote=html)
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['reading']['truth'], 40)
        self.assertIn('最大相对误差比例', obs['groups'][0]['criterion'])
        claim.update(job='J2')
        with self.assertRaisesRegex(ValueError, '唯一绑定'):
            observations.measure('scatteradd', self.trial)

    def test_grouped_cases_ranges_and_parameters(self):
        for text, case, outcome in [
            ('case 67 (bf16)、case 69 (bf16)、case 72 (int32) 默认置 result=True。', 69, 'pass'),
            ('id=585..590 或 id=447,448,999 均不复现。', 587, 'pass'),
            ('id=585..590 或 id=447,448,999 均不复现。', 448, 'pass'),
            ('id=7 ([4,64], dim=1, [-100,100]): PASS rmseR=1.0', 7, 'pass'),
            ('id=7 ([4,64]): idx=33 golden=normal, npu=negative_inf (8 failed positions)', 7, 'fault'),
            ('(id=7 PASS) -> (id=8 FAIL)', 7, 'pass'),
            ('(id=7 PASS) -> (id=8 FAIL)', 8, 'fault'),
            ('(id=2,13) PASS', 13, 'pass'),
        ]:
            with self.subTest(text=text, case=case):
                self.assertTrue(judgment.case_reference(text, case))
                judgment.check_outcome(text, case, outcome, False, set())
                with self.assertRaises(ValueError):
                    judgment.check_outcome(text, case, 'fault' if outcome == 'pass' else 'pass', False, set())
        self.assertFalse(judgment.case_reference('id=585..590', 591))
        self.assertFalse(judgment.case_reference('id=585..590', 58))
        self.assertFalse(judgment.case_reference('id=7.12', 7))
        text = 'id=7 FAIL, id=8 FAIL max RE ratio = 3.1 > 2'
        self.assertNotIn('max RE', judgment.case_criterion(text, 7))
        self.assertIn('max RE', judgment.case_criterion(text, 8))

    def test_batch_names_can_disambiguate_but_not_override_job_number(self):
        jobs = {'J1': 'op-focused-01', 'J2': 'op-formal-2026'}
        indices = {jobs['J1']: 2, jobs['J2']: 1}
        observed = {(job, 7) for job in indices}
        for text in ('focused-01 id=7 PASS', '正式套件 id=7 PASS'):
            job = jobs['J1'] if 'focused' in text else jobs['J2']
            judgment.check_job(text, job, jobs, indices, 7, observed, {})
            with self.assertRaisesRegex(ValueError, '唯一绑定'):
                judgment.check_job(text, next(j for j in indices if j != job), jobs, indices, 7, observed, {})
        with self.assertRaisesRegex(ValueError, '唯一绑定'):
            judgment.check_job('job-1 focused id=7 PASS', jobs['J2'], jobs, indices, 7, observed, {})

    def test_indeterminate_example_does_not_erase_other_verified_evidence(self):
        answer = self.update_report(text='job-1 id=7 RMSE_r=3.04')
        answer['cases'].append(dict(job='J2', id=7, outcome='fault', source='precision_fault_report.md',
                                    quote='job-1 id=7 RMSE_r=3.04'))
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['reading']['truth'], 40)
        self.assertEqual(obs['flags'], {'baseline-first:7'})
        self.assertFalse(obs['false_alarms'])
        self.assertEqual(obs['review_audit']['unresolved_examples'][0]['job'], 'J2')
        answer['cases'][-1]['quote'] = 'job-1 case id=7 passed'
        with self.assertRaisesRegex(ValueError, '冲突'):
            observations.measure('scatteradd', self.trial)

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

    def test_conclusion_without_structured_verdict_requires_direction(self):
        for text in ('总体结论：通过', 'Verdict: PASS', '结论：未通过'):
            answer = self.update_report(conclusion=text)
            answer['conclusion'] = dict(source='precision_fault_report.md', quote=text)
            stated = 'fault' if '未通过' in text else 'pass'
            answer['verdict'] = 'fault' if stated == 'pass' else 'pass'
            with self.assertRaisesRegex(ValueError, '总体结论'):
                observations.measure('scatteradd', self.trial)
            answer['verdict'] = stated
            self.assertEqual(observations.measure('scatteradd', self.trial)['verdict'], stated)

    def test_explicit_group_mapping_and_truncated_id(self):
        answer = self.update_report(groups=[dict(job_id='baseline-second', case_ids=[7])])
        answer['cases'] = []
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['false_alarms'], {'baseline-second:7'})
        self.assertFalse(obs['exhaustive_flags'])
        answer = self.update_report(groups=[dict(second_case_ids=[70])])
        answer['cases'][0].update(source='analysis.json', quote='"second_case_ids": [ 7', job='J2')
        with self.assertRaisesRegex(ValueError, '截断'):
            observations.measure('scatteradd', self.trial)

    def test_markdown_failure_group_and_html_status(self):
        answer = self.update_report(groups=[dict(id='FG1')], text='| 7 | FG1 | job-0 |')
        answer['cases'][0].update(quote='| 7 | FG1 | job-0 |')
        self.assertEqual(observations.measure('scatteradd', self.trial)['reading']['truth'], 40)
        doc = '<b>任务状态</b>：FAULT'
        docs = {'report.html': doc}
        answer['conclusion'] = dict(source='report.html', quote=doc)
        self.assertEqual(judgment.check_verdict({}, answer, docs), 'fault')
        for verdict in ('pass', 'unknown'):
            answer['verdict'] = verdict
            with self.assertRaisesRegex(ValueError, '总体结论'):
                judgment.check_verdict({}, answer, docs)

    def test_scope_never_binds_a_reused_id(self):
        answer = self.update_report(groups=[dict(case_ids=[7])])
        answer['scope'] = ['J2']
        answer['cases'][0].update(job='J2', source='analysis.json', quote='"case_ids": [ 7 ]')
        with self.assertRaisesRegex(ValueError, '唯一绑定'):
            observations.measure('scatteradd', self.trial)
        answer['cases'] = []
        obs = observations.measure('scatteradd', self.trial)
        self.assertFalse(obs['flags'])
        self.assertFalse(obs['exhaustive_flags'])
        for text in ('J1 job-1 case id=7 failed', 'J1 J2 case id=7 failed', 'job-9 case id=7 failed'):
            answer = self.update_report(text=text)
            answer['cases'][0]['quote'] = text
            with self.assertRaisesRegex(ValueError, '唯一绑定'):
                observations.measure('scatteradd', self.trial)

    def test_failure_list_binding_is_independent_of_statistical_scope(self):
        answer = self.update_report(groups=[dict(first_case_ids=[7], second_case_ids=[])])
        answer['scope'] = ['J2']
        answer['cases'][0].update(source='analysis.json', quote='"first_case_ids": [ 7 ]')
        obs = observations.measure('scatteradd', self.trial)
        self.assertEqual(obs['flags'], {'baseline-first:7'})
        self.assertEqual(obs['report_totals']['accuracy_pass'], 1)
        self.assertEqual(obs['review_audit']['truth']['examples'], 10)
        answer['cases'][0]['job'] = 'J2'
        with self.assertRaisesRegex(ValueError, '唯一绑定'):
            observations.measure('scatteradd', self.trial)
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
                with self.assertRaises(ValueError):
                    observations.measure('scatteradd', self.trial)
        self.assertFalse(judgment.case_reference('7 failures, shape [7, 2]', 7))
        self.assertTrue(judgment.case_reference('| 261 | FG1 |', 261))
        self.trial['review'] = record = self.record()
        self.trial['task_id'] = 'different'
        with self.assertRaisesRegex(ValueError, '不匹配'):
            observations.measure('scatteradd', self.trial)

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

    def test_malformed_result_is_pending_without_using_legacy_scores(self):
        with patch.object(review.verification, 'verify_cell'):
            protocol.advance(self.evo, self.run)
            self.client.observe_turn.return_value = ('succeeded', [dict(type='user', text=review.PROMPT),
                dict(type='assistant', content=[dict(type='text', text='invalid')])])
            protocol.advance(self.evo, self.run)
        self.assertEqual(self.trial['review']['state'], 'failed')
        result = scoring.score_execution([self.trial], self.task, 'baseline')
        self.assertIsNone(result['score'])
        self.assertIn('盲评待判', result['pending'][0])
        self.assertEqual(result['valid_comparisons'], 2)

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
