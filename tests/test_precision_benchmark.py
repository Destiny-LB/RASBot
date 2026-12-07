import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from copy import deepcopy
from rasbot.precision.benchmark import catalog, capability, scoring, efficiency
from rasbot.precision.benchmark.design import log_points, scatter_points, semantic_points
from rasbot.precision.promotion import decide


class BenchmarkPolicyTests(unittest.TestCase):
    def test_catalog_requires_exactly_the_two_registered_fixed_operators(self):
        template = Path(__file__).resolve().parents[1] / 'docs/precision-benchmark.example.json'
        valid = json.loads(template.read_bytes())
        normal, defect = valid['tasks']
        with tempfile.TemporaryDirectory() as tmp:
            store = SimpleNamespace(root=Path(tmp))
            file = catalog.path(store)
            file.write_bytes(template.read_bytes())
            self.assertEqual(catalog.load(store), valid)
            for patch in (
                {'fixed': dict(valid['fixed'], retired=['Ghost'])},
                {'fixed': {'normal': valid['fixed']['normal']}},
                {'fixed': None},
                {'tasks': [normal, defect, dict(slug='extra', kind='independent', reference='unused')]},
                {'tasks': [normal, normal]}, {'tasks': [normal]}, {'tasks': [None, defect]},
                {'tasks': [dict(normal, reference=' '), defect]},
                {'tasks': [dict(normal, kind='known_defect'), defect]},
                {'tasks': [dict(normal, atol=-1), defect]},
            ):
                with self.subTest(patch=patch):
                    file.write_text(json.dumps(dict(valid, **patch)))
                    with self.assertRaises(ValueError):
                        catalog.load(store)
            file.write_text('[]')
            with self.assertRaisesRegex(ValueError, 'schema'):
                catalog.load(store)

    def test_card_hours_include_attempts_and_card_count(self):
        job = dict(status='completed', timing=dict(started_at='2026-12-04T00:00:00',
                   finished_at='2026-12-04T01:00:00', device_ids=[0,1]))
        self.assertEqual(efficiency.usage([job])['card_hours'], 2)
        job['timing']['retry_count'] = 1
        self.assertIsNone(efficiency.usage([job])['card_hours'])

    def test_fixed_diagnosis_keeps_both_fixed_tasks_in_plan(self):
        tasks = [('n', 'normal'), ('f', 'known_defect'), ('i', 'independent'), ('j', 'independent')]
        data = dict(tasks=[dict(slug=s, kind=k) for s, k in tasks],
                    fixed=dict(normal=['n'], known_defect=['f']))
        available = ['n', 'f', 'i', 'j', 'unregistered']
        self.assertEqual(catalog.independent_pool(data, available), ['i', 'j', 'unregistered'])
        plan = catalog.select(data, ['i'], ['n', 'j'], available)
        self.assertEqual([t['slug'] for t in plan['tasks']], ['n', 'f', 'i'])
        for invalid in ['n', 'f', 'j', 'missing']:
            with self.subTest(slug=invalid), self.assertRaises(ValueError):
                catalog.select(data, [invalid], ['n', 'j'], available)

    def test_round_freezes_derived_rubric_from_unregistered_task(self):
        from test_evolution import EvolutionTests
        fixture = EvolutionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        slug = 'new-binary'
        folder = fixture.repo / 'tasks' / slug / '01_generate/interfaces'
        folder.mkdir(parents=True)
        schema = 'inputs: [{name: left, type: tensor, required: true}, {name: right, type: tensor, required: true}]'
        (folder / 'operator_schema.atk.yaml').write_text(schema)
        doc = folder / 'operator_doc.md'
        doc.write_text('left 与 right 的 shape 满足 broadcast 关系', encoding='utf8')
        run = fixture.evo.create([fixture.task], [slug], fixture.model, evolution_goal='transfer')
        doc.write_text('changed')
        rules = fixture.evo.get(run['id'])['benchmark']['tasks'][-1]['semantic_points']
        self.assertEqual([r['id'] for r in rules], ['same_shape', 'broadcast'])
        self.assertTrue(all(r['source'].endswith('operator_doc.md:1') for r in rules))
        for shape, expected in [([2, 3], [2, 0]), ([1, 3], [0, 2]), ([2, 4], [0, 0])]:
            row = dict(inputs=[dict(name='right', shape=shape), dict(name='left', shape=[2, 3])])
            self.assertEqual(list(semantic_points(row, {}, rules).values()), expected)

    def test_native_tensor_list_uses_declared_cardinalities(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        from rasbot.precision.benchmark.rubric import SCHEMA, derive
        from rasbot.precision.benchmark.observations import validate_inputs
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            schema = folder / SCHEMA
            schema.parent.mkdir(parents=True)
            schema.write_text('inputs: [{name: xs, type: tensors, required: true, tuple_numbers: {values: [2,3]}}]')
            rules = derive(folder)
            row = dict(inputs=[[dict(name='xs', shape=[1], dtype='fp32')] * 2])
            validate_inputs(row['inputs'])
            with self.assertRaisesRegex(ValueError, '输入规格'):
                validate_inputs([[None]])
            self.assertEqual(semantic_points(row, {}, rules), {'xs_count_2': 2, 'xs_count_3': 0})
            schema.write_text('inputs: [{name: n, type: attr, required: true, dtypes: {values: [int]}, '
                              'ranges: {valid: {values: [[0,8], [9,16]]}}}]')
            rules = derive(folder)
            self.assertEqual(semantic_points(dict(inputs=[dict(name='n', range_values=12)]), {}, rules),
                             {'n_range_1': 0, 'n_range_2': 2})
            schema.write_text('inputs: []')
            self.assertEqual(derive(folder), [])

    def test_missing_catalog_blocks_before_creating_run(self):
        from test_evolution import EvolutionTests
        fixture=EvolutionTests();fixture.setUp();self.addCleanup(fixture.doCleanups)
        catalog.path(fixture.runtime.store).unlink()
        with self.assertRaisesRegex(ValueError,'benchmark'):
            fixture.evo.create([fixture.task],['holdout'],fixture.model,evolution_goal='test')
        self.assertEqual(fixture.evo.list(),[])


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
        self.assertAlmostEqual(result['g'], .2*(expected-100))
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
        self.assertIsNone(self.decision()['e'])
        defect['candidate'] = deepcopy(defect['baseline'])
        normal['candidate']['card_hours'] = None
        independent['candidate']['score'] = None
        normal['baseline']['red_lines'] = [dict(rule='log1p_false_alarm', cases=[11])]
        self.assertEqual(self.decision()['state'], 'inconclusive')
        normal['candidate']['red_lines'] = [dict(rule='log1p_false_alarm', cases=[777])]
        decision = self.decision()
        self.assertEqual(decision['state'], 'rejected')
        self.assertEqual(decision['red_lines'], [dict(rule='log1p_false_alarm',cases=[777],slug='log',task_id='log')])

    def test_all_selected_independent_scores_are_required(self):
        second = dict(slug='i2', kind='independent', mandatory=False,
                      baseline=dict(score=50), candidate=dict(score=50))
        self.pairs.append(second)
        self.assertEqual(self.decision()['breakdown']['baseline']['independent'], 70)
        second['baseline']['score'] = None
        self.assertIsNone(self.decision()['breakdown']['baseline']['independent'])
        self.assertIsNone(self.decision()['q']['baseline'])


class JudgeTests(unittest.TestCase):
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
