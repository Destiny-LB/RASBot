import json
import tempfile
import unittest
from pathlib import Path
from copy import deepcopy
from rasbot.precision.benchmark import catalog, capability, scoring, efficiency
from rasbot.precision.benchmark.design import log_points, scatter_points, semantic_points
from rasbot.precision.decision import decide


class BenchmarkPolicyTests(unittest.TestCase):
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
            metrics = efficiency.task_duration(order, bounds, ['first', 'second'])
            self.assertEqual(metrics, dict(job_issue=None, elapsed_seconds=60,
                                           deducted_queue_seconds=20, effective_seconds=40))
        self.assertEqual(efficiency.task_duration([jobs[-1]], bounds)['effective_seconds'], 60)
        self.assertEqual(efficiency.task_duration(jobs, bounds, ['unverified'])['effective_seconds'], 60)
        self.assertEqual(efficiency.task_duration([], bounds)['effective_seconds'], 60)
        # Retries block overlapping deductions only. Invalid times never discard the task clock.
        for change, deduction in ((dict(retry_count=1), 10), (dict(submitted_at=None), 15),
                                  (dict(submitted_at=stamp(16)), 0), (dict(finished_at=stamp(14)), 0),
                                  (dict(finished_at='2026-12-04T08:02:00+08:00'), 10),
                                  (dict(submitted_at='2026-12-04T08:00:05'), 15),
                                  (dict(started_at=None), 10)):
            with self.subTest(change=change):
                amended = deepcopy(jobs)
                amended[0]['timing'].update(change)
                result = efficiency.task_duration(amended, bounds)
                self.assertEqual(result['elapsed_seconds'], 60)
                self.assertEqual(result['deducted_queue_seconds'], deduction)
                self.assertEqual(result['effective_seconds'], 60 - deduction)
        running = job('ongoing', 40, 45, 55, 'running')
        running['timing']['finished_at'] = None
        partial = efficiency.task_duration([jobs[0], running], bounds)
        self.assertEqual(partial['effective_seconds'], 45)
        self.assertTrue(partial['job_issue'])
        for change in (dict(preparation_started_at=None),
                       dict(delivery_checked_at=bounds['preparation_started_at'])):
            self.assertIsNone(efficiency.task_duration(jobs, dict(bounds, **change))['effective_seconds'])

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
        normal = dict(score=80, design=60, judgment=100, case_count=1,
                      verified_points=['tail'], effective_seconds=2, task_id='log')
        defect = dict(score=80, design=80, discovery=50, judgment=100, case_count=1,
                      verified_points=['small_updates'], discoveries={'F1': [911], 'F2': [22]}, effective_seconds=6)
        self.pairs = [dict(slug='log', kind='normal', mandatory=True, baseline=normal, candidate=deepcopy(normal)),
                      dict(slug='scatter', kind='known_defect', mandatory=True, baseline=defect, candidate=deepcopy(defect)),
                      dict(slug='abs', kind='independent', mandatory=False,
                           baseline=dict(score=90, case_count=1, effective_seconds=40),
                           candidate=dict(score=90, case_count=1, effective_seconds=40))]
        self.plan = dict(schema=catalog.SCHEMA)

    def decision(self):
        return decide(scoring.summarize(self.plan, self.pairs, []))

    def test_failed_execution_has_zero_cases_and_missing_evidence_stays_unknown(self):
        from unittest.mock import patch
        task = self.pairs[0]
        trial = dict(task_id='trial', slug=task['slug'], role='candidate', shared_inputs_sha256='shared')
        with patch.object(scoring, 'measure', side_effect=scoring.HarnessExecutionFailure('failed')):
            failed = scoring.score_execution([trial], task, 'candidate')
        self.assertEqual((failed['case_count'], failed['score']), (0, 0))
        missing = scoring.score_execution([], task, 'candidate')
        self.assertIsNone(missing['case_count'])
        for arm in (failed, missing):
            pair = dict(baseline=dict(case_count=1, effective_seconds=10),
                        candidate=dict(case_count=arm['case_count'], effective_seconds=1))
            result = efficiency.task_efficiency(pair)
            self.assertEqual(result['efficiency_status'], 'missing_comparison')
            self.assertIsNone(result['e'])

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
        with patch.object(scoring, 'measure', side_effect=lambda op, t: t['appraisal']), \
             patch.object(scoring, 'score', side_effect=lambda observation, task, *, candidate: observation):
            complete = decide(scoring.evaluate(trials, plan))
            self.assertEqual((complete['g'], complete['state']), (0, 'not_qualified'))
            self.assertEqual(complete['efficiency_metric'], 'effective_seconds')
            for pair in complete['pairs']:
                self.assertEqual(pair['baseline']['effective_seconds'], 9000)
                self.assertEqual(pair['candidate']['deducted_queue_seconds'], 1800)
                self.assertEqual(pair['e'], 100)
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
        self.assertAlmostEqual(result['e'], 100)
        self.assertEqual(result['g'], 0)
        self.assertEqual(result['state'], 'not_qualified')
        normal['candidate']['effective_seconds'] = None
        pending = self.decision()
        self.assertIsNone(normal['e'])
        self.assertEqual(defect['e'], 150)
        self.assertIsNone(pending['e'])
        self.assertIsNone(pending['g'])
        normal['candidate']['effective_seconds'] = 4
        self.assertEqual(self.decision()['state'], 'not_qualified')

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
        self.assertEqual(decision['state'], 'not_qualified')
        self.assertEqual(decision['red_lines'], [dict(rule='log1p_false_alarm',cases=[777],slug='log',task_id='log')])

    def test_exact_offsets_do_not_qualify_on_floating_point_noise(self):
        # E = 77 and 57 contribute -10 and -15. The quality gain offsets each exactly.
        for before, score in [(77, 81.25), (57, 96.875)]:
            with self.subTest(before=before):
                pairs = deepcopy(self.pairs)
                for pair in pairs:
                    pair['baseline']['effective_seconds'] = before
                    pair['candidate']['effective_seconds'] = 100
                pairs[-1]['baseline']['score'] = 50
                pairs[-1]['candidate']['score'] = score
                card = scoring.summarize(self.plan, pairs, [])
                self.assertEqual(card['g'], 0)
                self.assertEqual(decide(card)['reason'], '综合增益持平')
                self.assertEqual(decide(dict(card, g=4.5e-15))['state'], 'not_qualified')
                for lo, hi, state in [(4e-15, 8, 'inconclusive'), (-8, 4e-15, 'not_qualified')]:
                    decision = decide(dict(card, g=None, g_bounds=dict(lower=lo, upper=hi)))
                    self.assertEqual(decision['state'], state)

    def test_timing_only_decisions_use_weighted_bounds(self):
        from rasbot.precision.decision import paired_evidence_issue

        normal, defect, independent = self.pairs
        normal['candidate']['effective_seconds'] = None
        for diff, expected in [(15, 'inconclusive'), (-20, 'not_qualified'), (25, 'inconclusive'),
                               (-5, 'inconclusive'), (25.01, 'succeeded'), (-5.01, 'not_qualified'),
                               (-5 + 3e-13, 'inconclusive')]:
            with self.subTest(diff=diff):
                independent['baseline']['score'] = 10 if diff > 0 else 50
                independent['candidate']['score'] = independent['baseline']['score'] + diff / .4
                decision = self.decision()
                self.assertEqual(decision['state'], expected)
                self.assertEqual(normal['efficiency_status'], 'missing_timing')
                self.assertEqual(defect['e'], 100)
                self.assertIsNone(decision['g'])
                self.assertIsNone(decision['e'])
                self.assertIsNone(decision['efficiency_gain'])
                self.assertAlmostEqual(decision['g_bounds']['lower'], .8 * diff - 20)
                self.assertAlmostEqual(decision['g_bounds']['upper'], .8 * diff + 20)
                audit = paired_evidence_issue(dict(state='succeeded', decision=decision))
                self.assertEqual(audit is None, expected == 'succeeded')

        defect['baseline']['effective_seconds'] = None
        independent['baseline']['score'] = 10
        independent['candidate']['score'] = 100
        self.assertEqual(self.decision()['state'], 'succeeded')
        normal['candidate']['red_lines'] = [dict(rule='log1p_false_alarm')]
        decision = self.decision()
        self.assertEqual(decision['state'], 'not_qualified')
        self.assertIsNotNone(paired_evidence_issue(dict(state='succeeded', decision=decision)))

    def test_unfinished_jobs_block_decision_even_with_valid_clocks(self):
        bounds = dict(preparation_started_at="2026-12-04T00:00:00+00:00",
                      delivery_checked_at="2026-12-04T00:01:00+00:00")
        self.pairs[2]["baseline"]["score"] = 10
        arm = self.pairs[1]["candidate"]
        arm.update(efficiency.task_duration([dict(status="completed"), dict(status="running")], bounds))
        decision = self.decision()
        self.assertEqual(decision["state"], "inconclusive")
        self.assertIsNone(decision["g"])
        self.assertIsNone(decision["g_bounds"])
        metrics = efficiency.task_duration([dict(status="completed")], dict(bounds, interrupted=True))
        self.assertIsNone(metrics["effective_seconds"])
        self.assertIsNone(metrics["job_issue"])

    def test_gain_bounds_require_scorable_comparisons_and_usable_jobs(self):
        normal, defect, independent = self.pairs
        independent['baseline']['score'] = 10
        normal['baseline']['effective_seconds'] = None
        for jobs in ([], [dict(status='running')], [dict(status='failed', timing=dict(failure_origin='external'))]):
            with self.subTest(jobs=jobs):
                defect['candidate'].update(efficiency.task_duration(jobs))
                decision = self.decision()
                self.assertEqual(defect['efficiency_status'], 'unusable_jobs')
                self.assertIsNone(decision['g_bounds'])
                self.assertEqual(decision['state'], 'inconclusive')
        defect['candidate'].update(job_issue=None, case_count=0)
        decision = self.decision()
        self.assertGreater(decision['q']['candidate'] - decision['q']['baseline'], 5)
        self.assertEqual(defect['efficiency_status'], 'missing_comparison')
        self.assertIsNone(decision['g_bounds'])
        self.assertEqual(decision['state'], 'inconclusive')
        defect['candidate']['case_count'] = 1
        independent['candidate']['score'] = None
        self.assertIsNone(self.decision()['g_bounds'])

    def test_quality_decline_does_not_discount_speedup_or_override_red_lines(self):
        normal, defect, independent = self.pairs
        normal['candidate'].update(verified_points=[], design=40, effective_seconds=1.6)
        defect['candidate'].update(discoveries={}, discovery=0, effective_seconds=3)
        independent['candidate'].update(score=60, effective_seconds=20)
        result = self.decision()
        self.assertEqual([p['e'] for p in self.pairs], [125, 200, 200])
        expected = (125 * 200 * 200) ** (1/3)
        self.assertAlmostEqual(result['e'], expected)
        self.assertAlmostEqual(result['efficiency_gain'], 100 * (1 - 2 ** (-(expected - 103) / 20)))
        self.assertLess(result['q']['candidate'], result['q']['baseline'])
        self.assertEqual(result['state'], 'not_qualified')
        defect['baseline'].update(discoveries={}, discovery=0)
        independent['candidate']['score'] = 100
        self.assertEqual(self.decision()['state'], 'succeeded')
        defect['candidate']['red_lines'] = [dict(rule='scatteradd_f1_missed', cases=[1])]
        self.assertEqual(self.decision()['state'], 'not_qualified')
        self.assertAlmostEqual(self.decision()['e'], expected)

    def test_three_or_four_operators_have_equal_weight_regardless_of_duration(self):
        normal, defect, independent = self.pairs
        normal['baseline']['effective_seconds'] = 30
        normal['candidate']['effective_seconds'] = 20
        defect['baseline']['effective_seconds'] = 60
        defect['candidate']['effective_seconds'] = 50
        independent['candidate']['effective_seconds'] = 50
        result = self.decision()
        self.assertEqual([p['e'] for p in self.pairs], [150, 120, 80])
        self.assertAlmostEqual(result['e'], (150 * 120 * 80) ** (1/3))
        self.assertAlmostEqual(result['efficiency_gain'], 29.10362212)
        self.assertAlmostEqual(result['g'], 5.82072442)
        other = deepcopy(independent)
        other['slug'] = 'other'
        other['candidate']['effective_seconds'] = 80
        self.pairs.append(other)
        result = self.decision()
        self.assertAlmostEqual(result['e'], (150 * 120 * 80 * 50) ** .25)
        self.assertAlmostEqual(result['efficiency_gain'], -15.57282469)
        self.assertAlmostEqual(result['g'], -3.11456494)
        self.assertEqual(result['state'], 'not_qualified')

    def test_swapping_versions_cannot_reward_both_for_reciprocal_speedups(self):
        for pair, seconds in zip(self.pairs, [50, 200, 100]):
            pair['baseline']['effective_seconds'] = 100
            pair['candidate']['effective_seconds'] = seconds
        for _ in range(2):
            result = self.decision()
            self.assertAlmostEqual(result['e'], 100)
            self.assertEqual(result['efficiency_gain'], 0)
            self.assertEqual(result['g'], 0)
            self.assertEqual(result['state'], 'not_qualified')
            for pair in self.pairs:
                pair['baseline'], pair['candidate'] = pair['candidate'], pair['baseline']

    def test_quality_and_efficiency_can_be_missing_independently(self):
        independent = self.pairs[-1]
        independent['candidate'].update(score=None, effective_seconds=20)
        result = self.decision()
        self.assertIsNone(result['q']['candidate'])
        self.assertAlmostEqual(result['e'], 100 * 2 ** (1/3))
        self.assertIsNone(result['g'])
        self.assertEqual(result['state'], 'inconclusive')
        independent['candidate'].update(score=90, effective_seconds=None)
        result = self.decision()
        self.assertIsNone(result['e'])
        self.assertIsNone(result['efficiency_gain'])
        self.assertEqual(result['g_bounds'], dict(lower=-20, upper=20))
        self.assertIn('abs', result['efficiency_reason'])
        independent['candidate'].update(case_count=0, effective_seconds=20)
        result = self.decision()
        self.assertIsNone(result['e'])
        self.assertIsNone(result['g_bounds'])
        independent['candidate'].update(case_count=1, shared_inputs_sha256='different')
        self.assertIsNone(self.decision()['e'])
        self.assertEqual(independent['efficiency_status'], 'different_inputs')

    def test_efficiency_deadband_and_diminishing_returns_apply_after_averaging(self):
        small = 20 * (1 - 2 ** (-0.01 / 20))
        for ratio, gain in [(100, 0), (101, 0), (103, 0), (97, 0), (102.99, 0),
                            (103.01, small), (96.99, -small), (113, 5.857864376),
                            (123, 10), (77, -10), (143, 15), (57, -15),
                            (163, 17.5), (37, -17.5), (183, 18.75), (17, -18.75)]:
            with self.subTest(ratio=ratio):
                for pair in self.pairs:
                    pair['candidate']['effective_seconds'] = 100 * pair['baseline']['effective_seconds'] / ratio
                result = self.decision()
                self.assertAlmostEqual(result['e'], ratio)
                self.assertAlmostEqual(result['efficiency_gain'], 5 * gain)
                self.assertEqual((result['quality_weight'], result['efficiency_weight']), (0.8, 0.2))
                self.assertAlmostEqual(result['g'], gain)
                self.assertEqual(result['state'], 'succeeded' if gain > 0 else 'not_qualified')

    def test_exponential_gain_for_example_trial(self):
        for pair, ratio in zip(self.pairs, [181.76096824, 192.94478636, 162.08170882]):
            pair['candidate']['effective_seconds'] = 100 * pair['baseline']['effective_seconds'] / ratio
        self.pairs[-1]['candidate']['score'] -= 3.88 / .4
        result = self.decision()
        self.assertAlmostEqual(result['e'], 178.46616611)
        self.assertAlmostEqual(result['efficiency_gain'], 92.68657155)
        self.assertAlmostEqual(result['g'], .8 * -3.88 + .2 * result['efficiency_gain'])
        self.assertAlmostEqual(result['g'], 15.43331431)
        self.assertEqual(result['state'], 'succeeded')

    def test_gain_is_symmetric_and_marginal_returns_decrease(self):
        deltas = [13, 23, 33, 43, 53]
        gains = [efficiency.credited_gain(delta) for delta in deltas]
        self.assertEqual(gains, [-efficiency.credited_gain(-delta) for delta in deltas])
        increments = [b - a for a, b in zip(gains, gains[1:])]
        self.assertTrue(all(a > b > 0 for a, b in zip(increments, increments[1:])))
        self.assertLess(efficiency.credited_gain(1_000_000), 100)

    def test_exact_five_point_drop_can_pass_with_sufficient_efficiency(self):
        self.pairs[1]['candidate']['discovery'] -= 25
        for pair in self.pairs:
            pair['candidate']['effective_seconds'] = pair['baseline']['effective_seconds'] / 100
        result = self.decision()
        self.assertEqual(result['efficiency_half_gain'], 20)
        self.assertAlmostEqual(result['efficiency_gain'], 100)
        self.assertAlmostEqual(result['q']['candidate'] - result['q']['baseline'], -5)
        self.assertAlmostEqual(result['g'], 0.2 * result['efficiency_gain'] - 4)
        self.assertEqual(result['state'], 'succeeded')
        self.assertEqual(result['red_lines'], [])
        self.pairs[2]['candidate']['score'] -= 0.01
        blocked = self.decision()
        self.assertGreater(blocked['g'], 0)
        self.assertEqual(blocked['state'], 'not_qualified')
        self.assertEqual(blocked['red_lines'][0]['rule'], 'baseline_q_drop')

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
                    verdict=verdict,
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
            self.assertEqual(red, dict(rule='scatteradd_f1_missed', cases=[]))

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
