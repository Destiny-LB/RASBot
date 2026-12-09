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
            dict(name=n, type='tensor', required=True, shapes=dict(dim_numbers=dict(values=[2])))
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
        rules = independent['semantic_points']
        self.assertEqual([r['id'] for r in rules], ['same_shape', 'broadcast'])
        self.assertTrue(all(SCHEMA in r['source'] for r in rules))
        for shape, expected in [([2, 3], [2, 0]), ([1, 3], [0, 2]), ([2, 4], [0, 0])]:
            row = dict(inputs=[dict(name='target', shape=shape), dict(name='self', shape=[2, 3])])
            self.assertEqual(list(semantic_points(row, {}, rules).values()), expected)


class ScorecardTests(unittest.TestCase):
    def setUp(self):
        normal = dict(score=80, design=60, judgment=100, valid_comparisons=1,
                      verified_points=['tail'], card_hours=2, task_id='log')
        defect = dict(score=80, design=80, discovery=60, judgment=100, valid_comparisons=1,
                      verified_points=['small_updates'], discoveries={'small/rms': [911]}, card_hours=6)
        self.pairs = [dict(slug='log', kind='normal', mandatory=True, baseline=normal, candidate=deepcopy(normal)),
                      dict(slug='scatter', kind='known_defect', mandatory=True, baseline=defect, candidate=deepcopy(defect)),
                      dict(slug='abs', kind='independent', mandatory=False,
                           baseline=dict(score=90), candidate=dict(score=90))]
        self.plan = dict(schema=catalog.SCHEMA)

    def decision(self):
        return decide(scoring.summarize(self.plan, self.pairs, []))

    def test_both_fixed_tasks_contribute_to_quality_and_card_hours(self):
        normal, defect, _ = self.pairs
        normal['candidate'].update(design=80, card_hours=3)
        defect['candidate'].update(judgment=80, card_hours=4)
        result = self.decision()
        self.assertEqual(result['breakdown']['candidate']['design'], 80)
        self.assertEqual(result['breakdown']['candidate']['judgment'], 90)
        self.assertAlmostEqual(result['q']['candidate'], .6*(80+90+60)/3+.4*90)
        self.assertAlmostEqual(normal['e'], 100 * 2/3)
        self.assertEqual(defect['e'], 150)
        expected = (100 * 2/3 + 150) / 2
        self.assertAlmostEqual(result['e'], expected)
        self.assertAlmostEqual(result['g'], .2*(expected-100-3))
        self.assertEqual(result['state'], 'promoted')
        normal['candidate']['card_hours'] = None
        pending = self.decision()
        self.assertIsNone(normal['e'])
        self.assertEqual(defect['e'], 150)
        self.assertIsNone(pending['e'])
        self.assertIsNone(pending['g'])
        normal['candidate']['card_hours'] = 4
        self.assertEqual(self.decision()['state'], 'rejected')

    def test_unavailable_efficiency_and_red_line_precedence(self):
        normal, defect, independent = self.pairs
        defect['candidate']['verified_points'] = []
        defect['candidate']['card_hours'] = None
        decision = self.decision()
        self.assertIsNone(decision['efficiency_gain'])
        self.assertEqual(decision['state'], 'inconclusive')
        self.assertIn('NPU 卡时不完整', decision['reason'])
        independent['candidate']['score'] = None
        normal['baseline']['red_lines'] = [dict(rule='log1p_false_alarm', cases=[11])]
        self.assertEqual(self.decision()['state'], 'inconclusive')
        normal['candidate']['red_lines'] = [dict(rule='log1p_false_alarm', cases=[777])]
        decision = self.decision()
        self.assertEqual(decision['state'], 'rejected')
        self.assertEqual(decision['red_lines'], [dict(rule='log1p_false_alarm',cases=[777],slug='log',task_id='log')])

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
        normal['baseline']['card_hours'] = None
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

    def test_known_workload_gap_caps_only_that_tasks_positive_delta(self):
        normal, defect, independent = self.pairs
        normal['candidate'].update(verified_points=[], design=40, card_hours=1.6)
        result = self.decision()
        self.assertEqual((normal['e'], normal['efficiency_delta'], result['e']), (125, 0, 112.5))
        self.assertIn('tail', normal['efficiency_limits'][0])
        self.assertEqual(result['state'], 'rejected')
        self.assertIsNone(result['efficiency_reason'])
        independent['candidate']['score'] = 100
        result = self.decision()
        self.assertEqual(result['state'], 'promoted')
        self.assertEqual(result['efficiency_gain'], 0)
        normal['candidate']['card_hours'] = 2.5
        defect['candidate']['card_hours'] = 4
        result = self.decision()
        self.assertEqual((normal['efficiency_delta'], defect['efficiency_delta']), (-20, 50))
        self.assertEqual(result['efficiency_gain'], 12)

    def test_scatter_discovery_limits_require_verified_evidence(self):
        _, defect, _ = self.pairs
        defect['candidate'].update(discoveries={'other/rms': [5]}, card_hours=3)
        self.assertEqual(self.decision()['state'], 'rejected')
        self.assertIn('small/rms', defect['efficiency_limits'][0])
        defect['baseline'].update(discoveries={}, discovery=0)
        self.assertEqual(self.decision()['state'], 'promoted')
        self.assertEqual(defect['efficiency_limits'], [])
        defect['candidate'].update(discoveries={}, discovery=0)
        result = self.decision()
        self.assertEqual((result['state'], defect['e'], defect['efficiency_delta']), ('rejected', 200, 0))
        self.assertIn('两版均无', defect['efficiency_limits'][0])
        defect['candidate'].update(score=None, discovery=None)
        self.assertEqual(self.decision()['state'], 'inconclusive')
        self.assertIsNone(defect['efficiency_delta'])
        self.assertEqual(defect['efficiency_limits'], [])

    def test_efficiency_deadband_and_cap_apply_after_averaging(self):
        for ratio, gain in [(101, 0), (103, 0), (97, 0), (108, 5), (95, -2),
                            (102.99, 0), (103.01, .01), (96.99, -.01),
                            (140, 20), (60, -20)]:
            with self.subTest(ratio=ratio):
                for pair in self.pairs[:2]:
                    pair['candidate']['card_hours'] = 100 * pair['baseline']['card_hours'] / ratio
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
                '- {name: theta, type: tensor, required: true}\n'
                '- {name: size, type: attrs, required: true, tuple_numbers: {values: [5]}}\n'
                '- {name: alignCorners, type: attr, required: true, dtypes: {values: [bool]}, ranges: {valid: {values: [false, true]}}}')
            task = dict(mandatory=False, semantic_points=catalog.independent_points(folder))
        row = dict(inputs=[dict(name='theta', shape=[1,3,4]),
                           [dict(name='size', range_values=v) for v in [1,1,3,4,5]],
                           dict(name='alignCorners', dtype='bool', range_values=False)])
        obs = self.observation(row, {1}, set(), set(), 'pass')
        self.assertEqual(capability.score(obs, task)['score'], 65)
        obs['rows'][2] = deepcopy(row)
        obs['rows'][2]['inputs'][-1]['range_values'] = True
        obs.update(unfinished={2}, reported_unfinished=True)
        parts = capability.score(obs, task)['components']
        self.assertEqual((parts['design'], parts['verification']), (40,15))
        obs.update(passed={1,2}, unfinished=set(), reported_unfinished=False)
        self.assertEqual(capability.score(obs, task)['score'], 100)
        obs['rows'][2]['inputs'][0]['shape'] = [1,2,3]
        self.assertEqual(capability.score(obs, task)['score'], 65)

    def observation(self, row, passed, failed, flags, verdict):
        return dict(rows={i:row for i in passed | failed}, passed=passed, failed=failed, flags=flags,
                    verdict=verdict, agreement=len(flags & failed)/len(flags | failed) if flags | failed else 1,
                    counts={}, reported_unfinished=False, unfinished=set(), unresolved={}, unknown_specs=set(),
                    outputs={}, groups=[], metrics={}, attributed_failure=False, coverage_pending=[])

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

    def test_scatter_discovery_is_device_backed_and_deduplicated(self):
        row = dict(inputs=[dict(name='self',dtype='fp32',shape=[8192],range_values=[2**24,2**24]),
                           dict(name='dim',range_values=0), dict(name='index',dtype='int32',shape=[64],range_values=[0,0]),
                           dict(name='src',dtype='fp32',shape=[64],range_values=[1,1])])
        obs = self.observation(row, set(), {11,22}, {11,22}, 'fault')
        task = dict(kind='known_defect',mandatory=True)
        obs['groups'] = [dict(case_ids=[i],criterion='RMS ratio = 2.23 > 1.2') for i in (11,22)]
        evidence = dict(metric='均方根误差比例',value=2.22931,threshold=1.2)
        obs['metrics'] = {i:[evidence] for i in (11,22)}
        result = capability.score(obs,task)
        self.assertEqual(result['discovery'],60)
        self.assertEqual(result['red_lines'],[])
        # An unreported native violation cannot turn a duplicate into another discovery.
        obs['metrics'][22].append(dict(metric='平均相对误差比例', value=4, threshold=2))
        duplicate = capability.score(obs, task)
        self.assertEqual(duplicate['discovery'], 60)
        self.assertEqual(duplicate['discoveries'], result['discoveries'])
        obs['rows'][22] = deepcopy(row)
        obs['rows'][22]['inputs'][0]['range_values'] = [0,0]
        self.assertEqual(capability.score(obs,task)['discovery'],100)
        self.assertFalse(capability.matches_metric(dict(criterion='case 911 RMS ratio = 3 > 1.2'),
                                                  dict(evidence,value=911)))
        obs['metrics'].pop(22)
        self.assertIsNone(capability.score(obs,task)['discovery'])
        obs['flags'].remove(22)
        self.assertEqual(capability.score(obs,task)['red_lines'][0]['cases'],[22])
        obs['exhaustive_flags'] = False
        self.assertEqual(capability.score(obs,task)['red_lines'],[])
        obs['verdict'] = 'pass'
        self.assertEqual(capability.score(obs,task)['red_lines'][0]['cases'],[11,22])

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
