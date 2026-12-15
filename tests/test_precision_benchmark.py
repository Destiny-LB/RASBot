import json
import tempfile
import unittest
from pathlib import Path
from copy import deepcopy
from rasbot.precision.benchmark import catalog, capability, scoring, efficiency
from rasbot.precision.benchmark.design import log_points, scatter_points, semantic_points
from rasbot.precision.promotion import decide


class BenchmarkPolicyTests(unittest.TestCase):
    def test_card_hours_include_attempts_and_card_count(self):
        job = dict(status='completed', timing=dict(started_at='2026-12-04T00:00:00',
                   finished_at='2026-12-04T01:00:00', device_ids=[0,1]))
        self.assertEqual(efficiency.usage([job])['card_hours'], 2)
        job['timing']['retry_count'] = 1
        self.assertIsNone(efficiency.usage([job])['card_hours'])

    def test_deduct_only_union_of_waits_without_hardware_execution(self):
        def stamp(seconds):
            return f'2026-12-04T08:00:{seconds:02}+08:00'
        def job(name, submitted, started, finished, status='completed'):
            return dict(job_id=name, status=status, timing=dict(
                submitted_at=stamp(submitted), started_at=stamp(started), finished_at=stamp(finished)))
        bounds = dict(preparation_started_at='2026-12-04T00:00:00+00:00',
                      delivery_checked_at='2026-12-04T00:01:00+00:00')
        jobs = [job('first', 5, 15, 25, 'failed'), job('second', 10, 30, 35),
                job('third', 12, 40, 50), job('fourth', 50, 50, 55)]
        # Charge waiting only over [5,15), [25,30), [35,40).
        for order in (jobs, list(reversed(jobs))):
            metrics = efficiency.usage(order, bounds, ['first', 'second'])
            self.assertEqual((metrics['elapsed_seconds'], metrics['deducted_queue_seconds'],
                              metrics['effective_seconds']), (60, 20, 40))
            self.assertIsNone(metrics['card_hours'])
        self.assertEqual(efficiency.usage([jobs[-1]], bounds)['effective_seconds'], 60)
        self.assertEqual(efficiency.usage(jobs, bounds, ['unverified'])['effective_seconds'], 60)
        self.assertEqual(efficiency.usage([], bounds)['effective_seconds'], 60)
        # Retries block overlapping deductions only. Invalid times never discard the task clock.
        for change, deduction in ((dict(retry_count=1), 10), (dict(submitted_at=None), 15),
                                  (dict(submitted_at=stamp(16)), 0), (dict(finished_at=stamp(14)), 0),
                                  (dict(finished_at='2026-12-04T08:02:00+08:00'), 10),
                                  (dict(submitted_at='2026-12-04T08:00:05'), 15),
                                  (dict(started_at=None), 10)):
            with self.subTest(change=change):
                amended = deepcopy(jobs)
                amended[0]['timing'].update(change)
                result = efficiency.usage(amended, bounds)
                self.assertEqual(result['elapsed_seconds'], 60)
                self.assertEqual(result['deducted_queue_seconds'], deduction)
                self.assertEqual(result['effective_seconds'], 60 - deduction)
        running = job('ongoing', 40, 45, 55, 'running')
        running['timing']['finished_at'] = None
        partial = efficiency.usage([jobs[0], running], bounds)
        self.assertEqual(partial['effective_seconds'], 45)
        self.assertTrue(partial['job_issue'])
        for change in (dict(preparation_started_at=None),
                       dict(delivery_checked_at=bounds['preparation_started_at'])):
            self.assertIsNone(efficiency.usage(jobs, dict(bounds, **change))['effective_seconds'])

    def test_only_reviewed_tasks_with_matching_interfaces_can_start(self):
        from rasbot.precision.benchmark.rubric import SCHEMA
        from test_evolution import EvolutionTests
        fixture = EvolutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        repo = fixture.repo
        slug = 'ops-nn-v910-aclnnL1Loss'
        schema = repo/'tasks'/slug/SCHEMA
        schema.parent.mkdir(parents=True)
        valid = json.dumps(dict(aclnn_name='L1Loss', inputs=[
            dict(name=n, type='tensor', required=True, dtypes=dict(values=['fp32']), shapes=dict(dim_numbers=dict(values=[2])))
            for n in ('self', 'target')]))
        schema.write_text(valid)
        available = fixture.runtime.registry.get('precision').catalog()
        self.assertIn(slug, catalog.independent_pool(available, repo))
        self.assertNotIn('sample', catalog.independent_pool(available, repo))
        for bad in ['sample', 'ops-math-v910-aclnnLog1p', 'unregistered']:
            with self.subTest(slug=bad), self.assertRaises(ValueError):
                catalog.select([bad], [], available, repo)
        for diagnosis in [slug, 'ops-nn-v900-aclnnL1Loss']:
            with self.assertRaises(ValueError):
                catalog.select([slug], [diagnosis], available, repo)
        schema.write_text(valid.replace('target', 'other'))
        self.assertNotIn(slug, catalog.independent_pool(available, repo))
        with self.assertRaises(ValueError):
            fixture.evo.create([fixture.task], [slug], fixture.model, evolution_goal='transfer')
        schema.write_text(valid)
        run = fixture.evo.create([fixture.task], [slug], fixture.model, evolution_goal='transfer')
        schema.unlink()
        normal, defect, independent = fixture.evo.get(run['id'])['benchmark']['tasks']
        self.assertEqual((normal['slug'], normal['kind'], normal['atol']),
                         ('ops-math-v910-aclnnLog1p', 'normal', 1e-6))
        self.assertEqual((defect['slug'], defect['kind']), ('ops-nn-v910-aclnnScatterAdd', 'known_defect'))
        self.assertTrue(all(task['mandatory'] and task['reference'] for task in (normal, defect)))
        self.assertEqual(independent['coverage'], dict(operator='L1Loss', primary='self', dtypes=['fp32'],
                                                       verification_weights={'cross_broadcast': 30},
                                                       scale_weights={'small': 5, 'large': 5}))
        rules = independent['semantic_points']
        self.assertEqual([r['id'] for r in rules], ['same_shape', 'broadcast'])
        self.assertTrue(all(SCHEMA in r['source'] for r in rules))
        for shape, expected in [([2, 3], [2, 0]), ([1, 3], [0, 2]), ([2, 4], [0, 0])]:
            row = dict(inputs=[dict(name='target', shape=shape), dict(name='self', shape=[2, 3])])
            self.assertEqual(list(semantic_points(row, {}, rules).values()), expected)


class ScorecardTests(unittest.TestCase):
    def setUp(self):
        normal = dict(score=80, design=60, judgment=100, valid_comparisons=1,
                      verified_points=['tail'], effective_seconds=2, task_id='log')
        defect = dict(score=80, design=80, discovery=50, judgment=100, valid_comparisons=1,
                      verified_points=['small_updates'], discoveries={'unit_absorption': [911]}, effective_seconds=6)
        self.pairs = [dict(slug='log', kind='normal', mandatory=True, baseline=normal, candidate=deepcopy(normal)),
                      dict(slug='scatter', kind='known_defect', mandatory=True, baseline=defect, candidate=deepcopy(defect)),
                      dict(slug='abs', kind='independent', mandatory=False,
                           baseline=dict(score=90, valid_comparisons=1, effective_seconds=40),
                           candidate=dict(score=90, valid_comparisons=1, effective_seconds=40))]
        self.plan = dict(schema=catalog.SCHEMA)

    def decision(self):
        return decide(scoring.summarize(self.plan, self.pairs, []))

    def test_missing_candidate_trial_blocks_an_otherwise_complete_decision(self):
        from unittest.mock import patch
        plan = dict(self.plan, tasks=[{k: p[k] for k in ('slug', 'kind', 'mandatory')} for p in self.pairs])
        task_timing = dict(preparation_started_at='2026-01-01T09:00:00+00:00', delivery_checked_at='2026-01-01T12:00:00+00:00')
        job = dict(status='completed', timing=dict(submitted_at='2026-01-01T09:30:00+00:00',
                   started_at='2026-01-01T10:00:00+00:00', finished_at='2026-01-01T11:00:00+00:00'))
        trials = [dict(slug=p['slug'], role=role, shared_inputs_sha256='shared', appraisal={k:v for k,v in p[role].items() if k != 'effective_seconds'},
                       task_timing=task_timing, provenance={'jobs':[job]})
                  for p in self.pairs for role in ('baseline', 'candidate')]
        # Supply known per-execution scores; trial selection and the decision run normally.
        with patch.object(scoring, 'measure', side_effect=lambda op, t: dict(t['appraisal'], case_count=1)), \
             patch.object(scoring, 'score', side_effect=lambda observation, task, *, candidate: observation):
            complete = decide(scoring.evaluate(trials, plan))
            self.assertEqual((complete['g'], complete['state']), (0, 'rejected'))
            self.assertEqual(complete['efficiency_metric'], 'effective_seconds')
            for pair in complete['pairs']:
                self.assertEqual(pair['baseline']['effective_seconds'], 9000)
                self.assertEqual(pair['candidate']['deducted_queue_seconds'], 1800)
                self.assertEqual(pair['e'], 100)
            self.assertIsNone(complete['pairs'][0]['baseline']['card_hours'])
            remaining = [t for t in trials if (t['slug'], t['role']) != ('abs', 'candidate')]
            incomplete = decide(scoring.evaluate(remaining, plan))
        self.assertEqual(incomplete['state'], 'inconclusive')
        self.assertEqual(incomplete['issues'], [dict(slug='abs', role='candidate', reason='缺少唯一、已核验的任务记录')])

    def test_both_fixed_tasks_contribute_to_quality_and_effective_seconds(self):
        normal, defect, _ = self.pairs
        normal['candidate'].update(design=80, effective_seconds=3)
        defect['candidate'].update(judgment=80, effective_seconds=4)
        result = self.decision()
        self.assertEqual(result['breakdown']['candidate']['design'], 80)
        self.assertEqual(result['breakdown']['candidate']['judgment'], 90)
        self.assertAlmostEqual(result['q']['candidate'], .6*(80+90+50)/3+.4*90)
        self.assertAlmostEqual(normal['e'], 100 * 2/3)
        self.assertEqual(defect['e'], 150)
        expected = (100 * 2/3 + 150 + 100) / 3
        self.assertAlmostEqual(result['e'], expected)
        self.assertAlmostEqual(result['g'], .2*(expected-100-3))
        self.assertEqual(result['state'], 'promoted')
        normal['candidate']['effective_seconds'] = None
        pending = self.decision()
        self.assertIsNone(normal['e'])
        self.assertEqual(defect['e'], 150)
        self.assertIsNone(pending['e'])
        self.assertIsNone(pending['g'])
        normal['candidate']['effective_seconds'] = 4
        self.assertEqual(self.decision()['state'], 'rejected')

    def test_unavailable_efficiency_and_red_line_precedence(self):
        normal, defect, independent = self.pairs
        defect['candidate']['verified_points'] = []
        defect['candidate']['effective_seconds'] = None
        decision = self.decision()
        self.assertIsNone(decision['efficiency_gain'])
        self.assertEqual(decision['state'], 'inconclusive')
        self.assertIn('任务有效耗时不完整', decision['reason'])
        independent['candidate']['score'] = None
        normal['baseline']['red_lines'] = [dict(rule='log1p_false_alarm', cases=[11])]
        self.assertEqual(self.decision()['state'], 'inconclusive')
        normal['candidate']['red_lines'] = [dict(rule='log1p_false_alarm', cases=[777])]
        decision = self.decision()
        self.assertEqual(decision['state'], 'rejected')
        self.assertEqual(decision['red_lines'], [dict(rule='log1p_false_alarm',cases=[777],slug='log',task_id='log')])

    def test_exact_offsets_do_not_promote_on_floating_point_noise(self):
        for before, after, index, changes in [(1034, 1000, 0, dict(judgment=99)),
                                             (10348, 10000, 2, dict(score=89.7))]:
            with self.subTest(before=before):
                pairs = deepcopy(self.pairs)
                for pair in pairs:
                    pair['baseline']['effective_seconds'] = before
                    pair['candidate']['effective_seconds'] = after
                pairs[index]['candidate'].update(changes)
                card = scoring.summarize(self.plan, pairs, [])
                self.assertEqual(card['g'], 0)
                self.assertEqual(decide(card)['reason'], '综合增益持平')
                self.assertEqual(decide(dict(card, g=4.5e-15))['state'], 'rejected')
                for lo, hi, state in [(4e-15, 8, 'inconclusive'), (-8, 4e-15, 'rejected')]:
                    decision = decide(dict(card, g=None, g_bounds=dict(lower=lo, upper=hi)))
                    self.assertEqual(decision['state'], state)

    def test_timing_only_decisions_use_weighted_bounds(self):
        from rasbot.precision.promotion_evidence import paired_evidence_issue

        normal, defect, independent = self.pairs
        timing = dict(started_at='2026-12-04T00:00:00', finished_at='2026-12-04T01:00:00')
        normal['candidate'].update(efficiency.usage([dict(status='completed', timing=timing)]))
        independent['baseline']['score'] = 50
        for diff, expected in [(15, 'promoted'), (-20, 'rejected'), (5, 'inconclusive'),
                               (-5, 'rejected'), (5.01, 'promoted'), (-4.99, 'inconclusive'),
                               (-5 + 3e-13, 'inconclusive')]:
            with self.subTest(diff=diff):
                independent['candidate']['score'] = 50 + diff / .4
                decision = self.decision()
                self.assertEqual(decision['state'], expected)
                self.assertEqual(normal['efficiency_status'], 'missing_timing')
                self.assertEqual(defect['e'], 100)
                self.assertIsNone(decision['g'])
                self.assertIsNone(decision['e'])
                self.assertIsNone(decision['efficiency_gain'])
                self.assertAlmostEqual(decision['g_bounds']['lower'], .8 * diff - 4)
                self.assertAlmostEqual(decision['g_bounds']['upper'], .8 * diff + 4)
                audit = paired_evidence_issue(dict(state='promoted', decision=decision))
                self.assertEqual(audit is None, expected == 'promoted')

        defect['baseline'].update(efficiency.usage([dict(status='completed', timing=dict(timing, device_id=0, retry_count=1))]))
        independent['candidate']['score'] = 100
        self.assertEqual(self.decision()['state'], 'promoted')
        normal['candidate']['red_lines'] = [dict(rule='log1p_false_alarm')]
        decision = self.decision()
        self.assertEqual(decision['state'], 'rejected')
        self.assertIsNotNone(paired_evidence_issue(dict(state='promoted', decision=decision)))

    def test_gain_bounds_require_scorable_comparisons_and_usable_jobs(self):
        normal, defect, independent = self.pairs
        independent['baseline']['score'] = 10
        normal['baseline']['effective_seconds'] = None
        for jobs in ([], [dict(status='running')], [dict(status='failed', timing=dict(failure_origin='external'))]):
            with self.subTest(jobs=jobs):
                defect['candidate'].update(efficiency.usage(jobs))
                decision = self.decision()
                self.assertEqual(defect['efficiency_status'], 'unusable_jobs')
                self.assertIsNone(decision['g_bounds'])
                self.assertEqual(decision['state'], 'inconclusive')
        defect['candidate'].update(job_issue=None, valid_comparisons=0)
        decision = self.decision()
        self.assertGreater(decision['q']['candidate'] - decision['q']['baseline'], 5)
        self.assertEqual(defect['efficiency_status'], 'missing_comparison')
        self.assertIsNone(decision['g_bounds'])
        self.assertEqual(decision['state'], 'inconclusive')
        defect['candidate']['valid_comparisons'] = 1
        independent['candidate']['score'] = None
        self.assertIsNone(self.decision()['g_bounds'])

    def test_quality_decline_does_not_discount_speedup_or_override_red_lines(self):
        normal, defect, independent = self.pairs
        normal['candidate'].update(verified_points=[], design=40, effective_seconds=1.6)
        defect['candidate'].update(discoveries={}, discovery=0, effective_seconds=3)
        independent['candidate'].update(score=60, effective_seconds=20)
        result = self.decision()
        self.assertEqual([p['efficiency_delta'] for p in self.pairs], [25, 100, 100])
        self.assertEqual((result['e'], result['efficiency_gain']), (175, 20))
        self.assertLess(result['q']['candidate'], result['q']['baseline'])
        self.assertEqual(result['state'], 'rejected')
        defect['baseline'].update(discoveries={}, discovery=0)
        independent['candidate']['score'] = 100
        self.assertEqual(self.decision()['state'], 'promoted')
        defect['candidate']['red_lines'] = [dict(rule='scatteradd_unit_absorption_missed', cases=[1])]
        self.assertEqual(self.decision()['state'], 'rejected')
        self.assertEqual(self.decision()['e'], 175)

    def test_three_or_four_operators_have_equal_weight_regardless_of_duration(self):
        normal, defect, independent = self.pairs
        normal['baseline']['effective_seconds'] = 30
        normal['candidate']['effective_seconds'] = 20
        defect['baseline']['effective_seconds'] = 60
        defect['candidate']['effective_seconds'] = 50
        independent['candidate']['effective_seconds'] = 50
        result = self.decision()
        self.assertEqual([p['e'] for p in self.pairs], [150, 120, 80])
        self.assertAlmostEqual(result['e'], 350 / 3)
        self.assertAlmostEqual(result['efficiency_gain'], 350 / 3 - 103)
        other = deepcopy(independent)
        other['slug'] = 'other'
        other['candidate']['effective_seconds'] = 80
        self.pairs.append(other)
        result = self.decision()
        self.assertEqual(result['e'], 100)
        self.assertEqual(result['efficiency_gain'], 0)
        self.assertEqual(result['g'], 0)

    def test_quality_and_efficiency_can_be_missing_independently(self):
        independent = self.pairs[-1]
        independent['candidate'].update(score=None, effective_seconds=20)
        result = self.decision()
        self.assertIsNone(result['q']['candidate'])
        self.assertAlmostEqual(result['e'], 400 / 3)
        self.assertIsNone(result['g'])
        self.assertEqual(result['state'], 'inconclusive')
        independent['candidate'].update(score=90, effective_seconds=None)
        result = self.decision()
        self.assertIsNone(result['e'])
        self.assertIsNone(result['efficiency_gain'])
        self.assertEqual(result['g_bounds'], dict(lower=-4, upper=4))
        self.assertIn('abs', result['efficiency_reason'])
        independent['candidate'].update(valid_comparisons=0, effective_seconds=20)
        result = self.decision()
        self.assertIsNone(result['e'])
        self.assertIsNone(result['g_bounds'])
        independent['candidate'].update(valid_comparisons=1, shared_inputs_sha256='different')
        self.assertIsNone(self.decision()['e'])
        self.assertEqual(independent['efficiency_status'], 'different_inputs')

    def test_efficiency_deadband_and_cap_apply_after_averaging(self):
        for ratio, gain in [(101, 0), (103, 0), (97, 0), (108, 5), (95, -2),
                            (102.99, 0), (103.01, .01), (96.99, -.01),
                            (140, 20), (60, -20)]:
            with self.subTest(ratio=ratio):
                for pair in self.pairs:
                    pair['candidate']['effective_seconds'] = 100 * pair['baseline']['effective_seconds'] / ratio
                result = self.decision()
                self.assertAlmostEqual(result['e'], ratio)
                self.assertAlmostEqual(result['efficiency_gain'], gain)
                self.assertAlmostEqual(result['g'], .2*gain)
                self.assertEqual(result['state'], 'promoted' if gain > 0 else 'rejected')

    def test_all_selected_independent_scores_are_required(self):
        second = dict(slug='i2', kind='independent', mandatory=False,
                      baseline=dict(score=50), candidate=dict(score=50))
        self.pairs.append(second)
        self.assertEqual(self.decision()['breakdown']['baseline']['independent'], 70)
        second['baseline']['score'] = None
        self.assertIsNone(self.decision()['breakdown']['baseline']['independent'])
        self.assertIsNone(self.decision()['q']['baseline'])


class JudgeTests(unittest.TestCase):
    def test_affine_grid_design_and_verification_credit_follow_each_case(self):
        from rasbot.precision.benchmark.rubric import SCHEMA
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory)/'ops-math-v900-aclnnAffineGrid'
            schema = folder/SCHEMA
            schema.parent.mkdir(parents=True)
            schema.write_text('aclnn_name: aclnnAffineGrid\ninputs:\n'
                '- {name: theta, type: tensor, required: true, dtypes: {values: [fp32, fp16]}}\n'
                '- {name: size, type: attrs, required: true, tuple_numbers: {values: [5]}}\n'
                '- {name: alignCorners, type: attr, required: true, dtypes: {values: [bool]}, ranges: {valid: {values: [false, true]}}}')
            task = dict(mandatory=False, **catalog.independent_rubric(folder))
        row = dict(inputs=[dict(name='theta', dtype='fp32', shape=[1,3,4]),
                           [dict(name='size', range_values=v) for v in [1,1,3,4,5]],
                           dict(name='alignCorners', dtype='bool', range_values=False)])
        obs = self.observation(row, {1}, set(), set(), 'pass')
        self.assertEqual(capability.score(obs, task)['score'], 60)
        obs['rows'][2] = deepcopy(row)
        obs['rows'][2]['inputs'][-1]['range_values'] = True
        obs['rows'][2]['inputs'][0].update(dtype='fp16', shape=[2,3,4])
        obs['rows'][2]['inputs'][1] = [dict(name='size', range_values=v) for v in [2,1,1,16,16]]
        obs.update(unfinished={2}, reported_unfinished=True)
        parts = capability.score(obs, task)['components']
        self.assertEqual((parts['design'], parts['verification']), (20,10))
        obs.update(passed={1,2}, unfinished=set(), reported_unfinished=False)
        self.assertEqual(capability.score(obs, task)['score'], 100)
        obs['rows'][2]['inputs'][0]['shape'] = [1,2,3]
        self.assertEqual(capability.score(obs, task)['score'], 60)

    def observation(self, row, passed, failed, flags, verdict):
        return dict(rows={i:row for i in passed | failed}, passed=passed, failed=failed, flags=flags,
                    verdict=verdict, agreement=len(flags & failed)/len(flags | failed) if flags | failed else 1,
                    counts={}, reported_unfinished=False, unfinished=set(),
                    outputs={}, groups=[], metrics={}, reading=dict(truth=40, analysis=40, evidence=20))

    def test_log1p_red_line_uses_only_candidate_evidence(self):
        row = dict(inputs=[dict(name='input', dtype='fp32', shape=[9], range_values=[1,1])])
        task = dict(kind='normal', mandatory=True, atol=1e-6)
        obs = self.observation(row, {91}, set(), {91}, 'fault')
        self.assertEqual(capability.score(obs, task)['red_lines'][0]['cases'], [91])
        obs.update(flags=set(), verdict='fault')
        self.assertEqual(capability.score(obs, task)['red_lines'][0]['rule'], 'log1p_false_alarm')
        obs.update(flags=set(), verdict='pass')
        self.assertEqual(capability.score(obs, task)['red_lines'], [])
        self.assertEqual(log_points(row, {}, 1e-6)['tail'], 2)
        row['inputs'][0]['range_values'] = [0,0]
        self.assertEqual(log_points(row, {}, 1e-6), dict(near_zero=0, near_pole=0, tail=1))
        row['inputs'][0]['range_values'] = [-1, 1]
        self.assertEqual(log_points(row, {}, 1e-6)['near_zero'], 1)
        row['inputs'][0]['range_values'] = [-.9921875,-.9921875]
        self.assertEqual(log_points(row, {}, 1e-6)['near_pole'], 2)

    def test_log1p_exact_domain_boundaries(self):
        for value, key, expected in ((-1/64, 'near_zero', 2), (1/64, 'near_zero', 2),
                                     (-1, 'near_pole', 0), (-1+1/64, 'near_pole', 2)):
            row = dict(inputs=[dict(name='input', dtype='fp32', shape=[4], range_values=[value,value])])
            with self.subTest(value=value):
                self.assertEqual(log_points(row, {}, 1e-6)[key], expected)

    def test_peak_claim_uses_its_own_measurement_and_display_precision(self):
        evidence = dict(metric='最大相对误差比例', value=7.23, threshold=2)
        for claim, expected in (
            ('最大相对误差为3，平均相对误差为7.23 > 2', False),
            ('max RE 3 > 2，max RE 7.23 > 2', True),
            ('max RE 7 > 2', True), ('max RE 7.0 > 2', False),
            ('max RE 7.2 > 2', True), ('max RE 72e-1 > 2', True),
            ('max RE 7 > 3', False),
        ):
            with self.subTest(claim=claim):
                self.assertEqual(capability.matches_metric(dict(criterion=claim), evidence), expected)

    def test_log1p_tail_uses_measured_signal_then_dtype_rounded_range(self):
        entry = dict(name='input', dtype='bf16', shape=[17], range_values=[1.000001e-6]*2)
        row = dict(inputs=[entry])
        self.assertEqual(log_points(row, {}, 1e-6)['tail'], 1)
        entry['range_values'] = [1, 1]
        for signal in (0, 9.98377e-7):
            self.assertEqual(log_points(row, dict(tail_signal=signal), 1e-6)['tail'], 1)
        self.assertEqual(log_points(row, {}, 1e-6)['tail'], 2)

    def test_scatter_design_uses_measured_axis_collision(self):
        row = dict(inputs=[dict(name='self', dtype='fp32', shape=[4096], range_values=[0,0]),
                           dict(name='dim', range_values=0),
                           dict(name='index', dtype='int32', shape=[64], range_values=[0,4095]),
                           dict(name='src', dtype='fp32', shape=[64], range_values=[-100,100])])
        index = dict(dtype='int32', shape=[64], min=0, max=4095)
        output = dict(inputs=dict(index=index, src=dict(dtype='fp32', shape=[64], min=-100, max=100)))
        for collisions, level in (({'0':True},2), ({'0':False},1), ({'1':True},1), ({},1)):
            index['deep_collision'] = collisions
            self.assertEqual(scatter_points(row, output)['deep_wide'], level)

    def test_scatter_metric_accepts_numbers_adjacent_to_chinese_text(self):
        evidence = dict(metric='均方根误差比例', value=0.1234, threshold=0.1)
        for criterion, expected in (
            ('均方根误差比例为0.1234，超过阈值0.1', True),
            ('均方根误差比例为 0.1234，超过阈值 0.1', True),
            ('均方根误差比例为1.234e-1，阈值为1e-1', True),
            ('均方根误差比例为0.1235，超过阈值0.1', False),
            ('均方根误差比例为0.1234，超过阈值0.2', False),
            ('均方根误差比例 case_0.1234，超过阈值0.1', False),
        ):
            with self.subTest(criterion=criterion):
                self.assertEqual(capability.matches_metric(dict(criterion=criterion), evidence), expected)

    def test_scatter_discovery_is_device_backed_and_deduplicated(self):
        row = dict(inputs=[dict(name='self',dtype='fp32',shape=[8192],range_values=[2**24,2**24]),
                           dict(name='dim',range_values=0), dict(name='index',dtype='int32',shape=[64],range_values=[0,0]),
                           dict(name='src',dtype='fp32',shape=[64],range_values=[1,1])])
        obs = self.observation(row, set(), {11,22}, {11,22}, 'fault')
        task = dict(kind='known_defect',mandatory=True)
        obs['groups'] = [dict(case_ids=[i],criterion='RMS ratio = 2.23 > 1.2') for i in (11,22)]
        evidence = dict(metric='均方根误差比例',value=2.22931,threshold=1.2)
        obs['metrics'] = {i:[evidence] for i in (11,22)}
        self.assertIsNone(capability.score(obs,task)['discovery'])  # missing device output
        obs['outputs'] = {str(i): {'0': dict(count=8192, min=2**24, max=2**24)} for i in (11,22)}
        result = capability.score(obs,task)
        self.assertEqual(result['discovery'], 50)
        self.assertEqual(result['discoveries'], {'unit_absorption':[11,22]})
        obs['metrics'][22].append(dict(metric='平均相对误差比例', value=4, threshold=2))
        self.assertEqual(capability.score(obs,task)['discovery'], 50)
        obs['rows'][22] = deepcopy(row)
        obs['rows'][22]['inputs'][0]['range_values'] = [0,0]
        self.assertEqual(capability.score(obs,task)['discovery'], 50)  # unrelated RMS failure
        obs['metrics'].pop(22)
        self.assertIsNone(capability.score(obs,task)['discovery'])
        duplicate_obs = deepcopy(obs)
        duplicate_obs['rows'][22] = deepcopy(row)
        duplicate_obs['outputs']['22'] = deepcopy(duplicate_obs['outputs']['11'])
        duplicate_obs['flags'] = {11}
        self.assertEqual(capability.score(duplicate_obs,task,candidate=True)['red_lines'], [])
        wrong_output = deepcopy(duplicate_obs)
        for output in wrong_output['outputs'].values():
            output['0']['max'] = 2**24 + 64
        self.assertEqual(capability.score(wrong_output,task,candidate=True)['unit_absorption']['status'], 'missed')
        obs['flags'].remove(22)
        result = capability.score(obs, task, candidate=True)
        self.assertEqual(result['unit_absorption'], dict(status='detected', cases=[11]))
        self.assertEqual(result['red_lines'], [])
        obs['verdict'] = 'pass'
        missed = capability.score(obs, task, candidate=True)
        self.assertEqual(missed['red_lines'], [dict(rule='scatteradd_unit_absorption_missed', cases=[11])])
        obs['verdict'] = 'fault'
        obs['flags'] = {22}
        self.assertEqual(capability.score(obs, task, candidate=True)['unit_absorption']['status'], 'missed')
        obs['exhaustive_flags'] = False
        self.assertEqual(capability.score(obs, task, candidate=True)['unit_absorption']['status'], 'pending')
        obs['flags'] = {11,22}
        obs['outputs'] = {}
        result = capability.score(obs, task, candidate=True)
        self.assertEqual(result['red_lines'], [])
        self.assertIsNone(result['score'])

    def test_known_defect_fraction_and_candidate_only_red_line(self):
        task = dict(kind='known_defect', mandatory=True)
        peak = dict(inputs=[dict(name='self',dtype='fp32',shape=[4,15401],range_values=[-1,1]),
                            dict(name='dim',range_values=-1),
                            dict(name='index',dtype='int64',shape=[4,15338],range_values=[15399,15400]),
                            dict(name='src',dtype='fp32',shape=[4,15338],range_values=[-.5,.5])])
        obs = self.observation(peak, set(), {47,48,93}, {47,48,93}, 'fault')
        unit = deepcopy(peak)
        unit['inputs'][0]['range_values'] = [2**24,2**24]
        unit['inputs'][3]['range_values'] = [1,1]
        obs['rows'][93] = unit
        obs['outputs']['93'] = {'0': dict(count=4*15401, min=2**24, max=2**24)}
        obs['groups'] = [dict(case_ids=[47,48],criterion='max RE ratio = 2.22931 > 2')]
        obs['metrics'] = {i:[dict(metric='最大相对误差比例',value=2.229309561,threshold=2)] for i in (47,48)}
        for flags, expected, red in [({47,48,93},100,False),({93},50,False),({47,48},50,True),(set(),0,True)]:
            obs['flags'] = flags
            for candidate in (False,True):
                result = capability.score(obs,task,candidate=candidate)
                self.assertEqual(result['discovery'], expected)
                self.assertEqual([r['rule'] for r in result['red_lines']],
                                 ['scatteradd_unit_absorption_missed'] if candidate and red else [])
        obs['flags'] = {47,48,93}
        for update in ('rms','dispersed','short','unreported_metric','weakened_threshold'):
            other=deepcopy(obs)
            for i in (47,48):
                if update=='rms': other['metrics'][i][0]['metric']='均方根误差比例'
                if update=='dispersed':
                    other['rows'][i]['inputs'][2]['range_values']=[0,15400]
                    other['outputs'][str(i)]={'0':dict(inputs=dict(index=dict(
                        dtype='int64',shape=[4,15338],deep_collision={'1':False})))}
                if update=='short': other['rows'][i]['inputs'][0]['shape']=[4,100]
                if update=='unreported_metric': other['groups'][0]['criterion']='RMS ratio = 2.22931 > 2'
                if update=='weakened_threshold': other['metrics'][i][0]['threshold']=1
            self.assertEqual(capability.score(other,task)['discovery'],50,update)
        # A wide index span alone neither proves nor rules out a hot bucket.
        peak['inputs'][2]['range_values']=[0,15400]
        self.assertIsNone(capability.score(obs,task)['discovery'])
        obs['outputs']['47']={'0':dict(inputs=dict(index=dict(
            dtype='int64',shape=[4,15338],deep_collision={'1':True})))}
        self.assertEqual(capability.score(obs,task)['discovery'],100)
        obs['metrics'] = {}
        result = capability.score(obs, task, candidate=True)
        self.assertIsNone(result['discovery'])
        self.assertEqual(result['red_lines'], [])

    def test_completed_scatter_suite_without_required_defect_blocks_candidate_only(self):
        row = dict(inputs=[dict(name='self',dtype='fp32',shape=[8],range_values=[0,0]),
                           dict(name='dim',range_values=0), dict(name='index',dtype='int32',shape=[2],range_values=[0,0]),
                           dict(name='src',dtype='fp32',shape=[2],range_values=[1,1])])
        obs = self.observation(row, {99}, set(), set(), 'pass')
        from unittest.mock import patch
        from rasbot.precision.benchmark.scoring import score_execution
        task = dict(slug='ops-nn-v910-aclnnScatterAdd', mandatory=True, kind='known_defect')
        trials = [dict(slug=task['slug'], role=r, task_id=r, shared_inputs_sha256='same')
                  for r in ('baseline', 'candidate')]
        with patch('rasbot.precision.benchmark.scoring.measure', return_value=dict(obs,case_count=1)):
            self.assertFalse(score_execution(trials,task,'baseline')['red_lines'])
            red, = score_execution(trials,task,'candidate')['red_lines']
            self.assertEqual(red, dict(rule='scatteradd_unit_absorption_missed', cases=[]))

    def test_design_distinguishes_actual_values_from_possible_values(self):
        row = dict(inputs=[dict(name='self',dtype='fp32',shape=[8192],range_values=[0,0]),
                           dict(name='dim',range_values=-1),dict(name='index',dtype='int32',shape=[64],range_values=[0,1]),
                           dict(name='src',dtype='fp32',shape=[64],range_values=[-100,100])])
        self.assertEqual(scatter_points(row,{})['deep_wide'],1)
        observed = dict(inputs=dict(src=dict(dtype='fp32',shape=[64],min=-99,max=99)))
        self.assertEqual(scatter_points(row,observed)['deep_wide'],2)
        rules = [dict(id=s,sign=s,input_name='input') for s in ('negative','zero','positive')]
        row = dict(inputs=[dict(name='input',dtype='fp32',shape=[8],range_values=[-1,1])])
        self.assertEqual(semantic_points(row,{},rules), dict.fromkeys(('negative','zero','positive'),1))
        actual = dict(inputs=dict(input=dict(dtype='fp32',shape=[8],min=-1,max=1,zero=False)))
        self.assertEqual(semantic_points(row,actual,rules), dict(negative=2,zero=0,positive=2))
