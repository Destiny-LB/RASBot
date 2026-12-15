import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from rasbot.precision.benchmark import capability, catalog, rubric, structural
from rasbot.precision.benchmark.catalog import INDEPENDENT_PROFILES


def tensor(name, shape, dtype='fp32', span=None):
    return dict(name=name, shape=shape, dtype=dtype, range_values=span)


def attr(name, value):
    if isinstance(value, list):
        return [attr(name, v) for v in value]
    return dict(name=name, dtype='bool' if type(value) is bool else 'int', range_values=value)


def task_for(op):
    _, mode, names = next(p for p in INDEPENDENT_PROFILES.values() if p[0] == op)
    if mode == 'sign':
        rules = [dict(id=s, sign=s, input_name='input') for s in ('negative', 'zero', 'positive')]
    elif mode == 'broadcast':
        rules = [dict(id=k, inputs=list(names), shape_relation=k) for k in ('broadcast', 'same_shape')]
    else:
        rules = [dict(id=k, inputs=list(names), structural=mode, ranks=list(range(1,9)),
                      spans=[[-8, 50]], counts=[2, 3, 4]) for k in structural.MODES[mode]]
    return dict(mandatory=False, semantic_points=rules,
                coverage=dict(operator=op, primary=names[0], dtypes=['fp32','fp16','bf16','complex64','int32']))


def score(op, cases, failed=(), outputs=None, task=None):
    rows = {i: dict(inputs=inputs, id=i) for i, inputs in enumerate(cases)}
    samples = {i: [dict(row=row, job='run', passed=i not in failed, output=(outputs or {}).get(i, {}))]
               for i, row in rows.items()}
    obs = dict(rows=rows, passed=set(rows)-set(failed), failed=set(failed), samples=samples,
               flags=set(failed), verdict='fault' if failed else 'pass', agreement=1,
               counts={}, reported_unfinished=False, reading=dict(truth=40, analysis=40, evidence=20))
    return capability.score(obs, task or task_for(op))


def scan(shape, axis, dtype='fp32', span=None):
    return [tensor('self', shape, dtype, span), attr('dim', axis)]


class IndependentScores(unittest.TestCase):
    def test_basic_directions_are_not_stress_and_repetition_does_not_pay(self):
        cases = [scan([4,8], 0), scan([4,8], 1)]
        basic = score('Cumsum', cases)
        self.assertEqual(basic['design_breakdown'], dict(behavior=20, dtype=2.5, scale=5))
        self.assertEqual(basic['components']['verification'], 0)
        self.assertEqual(score('Cumsum', cases * 500)['components'], basic['components'])
        cases.extend([scan([2,256], -1, 'fp16'), scan([256,2], 0, 'int32'), scan([2,3], 1, 'complex64')])
        full = score('Cumsum', cases, failed=[2])
        self.assertEqual(full['score'], 100)
        self.assertEqual(full['verification_evidence']['low_precision_long'],
                         dict(job='run', case_id=2, passed=False))
        self.assertEqual(full['verified_points'], ['long_contiguous', 'long_strided', 'low_precision_long'])

    def test_risk_requires_conditions_in_the_same_comparison(self):
        cases = [scan([2,255], 1, 'fp16'), scan([256,1], 0), scan([1,4], 0, 'fp16')]
        self.assertEqual(score('Cumsum', cases)['verified_points'], ['long_contiguous'])
        cases.extend([scan([256,2], 2, 'fp16'), scan([256,2], 0, 'unsupported')])
        self.assertEqual(score('Cumsum', cases)['verified_points'], ['long_contiguous'])
        task = task_for('Cumsum')
        task['coverage']['dtypes'] = ['fp16', 'bf16']
        scoped = score('Cumsum', cases, task=task)
        self.assertEqual(scoped['design_breakdown']['dtype'], 10)
        self.assertEqual(scoped['verified_points'], [])

    def test_unverifiable_comparisons_and_missing_rubric_do_not_get_credit(self):
        row = dict(id=17, inputs=scan([256], 0, 'fp16'))
        obs = dict(rows={17: row}, passed=set(), failed=set(), flags=set(), verdict='pass',
                   counts={}, reported_unfinished=True, agreement=1, samples={})
        task = task_for('Cumsum')
        result = capability.score(obs, task)
        self.assertIsNone(result['score'])
        self.assertEqual(result['verified_points'], [])
        obs.update(passed={17}, samples={17: [dict(row=row, job='a', passed=None, output={}),
                                            dict(row=row, job='b', passed=True, output={})]})
        result = capability.score(obs, task)
        self.assertEqual(result['verification_evidence']['long_contiguous']['job'], 'b')
        task.pop('coverage')
        self.assertIsNone(capability.score(obs, task)['score'])

    def test_actual_input_overrides_range_and_must_match_the_tensor(self):
        inputs = [tensor('input', [4], 'fp32', [-1,1])]
        self.assertEqual(score('Abs', [inputs])['verified_points'], [])
        data = dict(shape=[4], dtype='fp32', min=-1, max=1, near_zero=True)
        outputs = {0: dict(inputs=dict(input=data))}
        self.assertEqual(score('Abs', [inputs], outputs=outputs)['verified_points'], ['mixed_signs','near_zero'])
        data['shape'] = [5]
        self.assertEqual(score('Abs', [inputs], outputs=outputs)['verified_points'], [])
        tied = scan([4,3], 0, span=[1,1])
        self.assertEqual(score('Cummax', [tied])['verified_points'], ['tied_maxima'])
        data.update(shape=[4,3])
        self.assertEqual(score('Cummax', [tied], outputs=outputs)['verified_points'], [])

    def test_multitensor_risks_require_real_broadcast_and_operator_conditions(self):
        base = [tensor('self', [16,1]), tensor('tensor1', [16]), tensor('tensor2', [16,16])]
        self.assertEqual(score('Addcmul', [base + [attr('value', -1)]])['components']['verification'], 30)
        div = base + [attr('value', 1)]
        for span, value in [([-0.01,0.01],20), ([0,0],20), ([0.001,0.01],30)]:
            div[2]['range_values'] = span
            self.assertEqual(score('Addcdiv', [div])['components']['verification'], value)
        loss = [tensor('self', [16,1]), tensor('target', [16]), attr('reduction', 1)]
        self.assertEqual(score('L1Loss', [loss])['components']['verification'], 30)
        loss[1]['shape'] = [1,16]
        self.assertEqual(score('L1Loss', [loss])['verified_points'], ['cross_broadcast', 'large_reduction'])
        loss[1]['shape'] = [2,16]
        self.assertEqual(score('L1Loss', [loss])['components']['design'], 0)

    def test_structural_risks(self):
        cases = {
            'Cat': [[tensor('self', [2,n,3]) for n in [1,2,4]], attr('dim', 1)],
            'ReduceSum': [tensor('self', [16,16,2]), attr('dims', [0,1]), attr('keepdim', False)],
            'AdaptiveAvgPool3d': [tensor('input', [1,23,13,5]), attr('outputSize', [5,5,5])],
        }
        for op, inputs in cases.items():
            with self.subTest(op=op):
                self.assertEqual(score(op, [inputs])['components']['verification'], 30)


class FrozenWeights(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def freeze(self, op, inputs):
        slug = next(s for s, profile in INDEPENDENT_PROFILES.items() if profile[0] == op)
        folder = self.root / 'tasks' / slug
        path = folder / rubric.SCHEMA
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(aclnn_name=op, inputs=inputs)))
        return dict(mandatory=False, **catalog.independent_rubric(folder))

    @staticmethod
    def entry(name, kind='tensor', types=('fp32',), ranks=(1, 2), values=None):
        data = dict(name=name, type=kind, required=True, dtypes=dict(values=types))
        if kind in ('tensor', 'tensors'):
            data['shapes'] = dict(dim_numbers=dict(values=ranks))
        if values is not None:
            data['ranges'] = dict(valid=dict(values=values))
        return data

    def test_abs_no_complex_redistributes_but_no_generated_complex_does_not(self):
        task = self.freeze('Abs', [self.entry('input')])
        self.assertEqual(task['coverage']['verification_weights'], dict(mixed_signs=15, near_zero=15))
        new = self.freeze('Abs', [self.entry('input', types=['fp32', 'complex64'])])
        cases = [[tensor('input', [4], span=[-1, 1])], [tensor('input', [4], span=[.001, .002])]]
        outputs = {0: dict(inputs=dict(input=dict(shape=[4], dtype='fp32', min=-1, max=1)))}
        for frozen, expected in ((task, 30), (new, 20)):
            result = score('Abs', cases, outputs=outputs, task=frozen)
            self.assertEqual(result['components']['verification'], expected)
            self.assertEqual(result['components']['judgment'], 30)
            self.assertEqual(score('Abs', cases[:1], outputs=outputs, task=frozen)['components']['verification'],
                             expected / 2)
        self.assertEqual(score('Abs', cases * 5, outputs=outputs, task=task)['components']['verification'], 30)

    def test_scan_filters_dtype_and_axes_before_measuring_both_arms(self):
        dim = self.entry('dim', 'attr', ['int'], values=[-1, 0])
        task = self.freeze('Cumsum', [self.entry('self'), dim])
        self.assertEqual(task['coverage']['verification_weights'], dict(long_contiguous=15, long_strided=15))
        self.assertEqual(score('Cumsum', [scan([256, 2], 0)], task=task)['components']['verification'], 15)
        dim['ranges']['valid']['values'] = [-1]
        only_last = self.freeze('Cumsum', [self.entry('self'), dim])
        self.assertEqual([r['id'] for r in only_last['semantic_points']], ['last_axis'])
        self.assertEqual(only_last['coverage']['verification_weights'], {'long_contiguous': 30})
        result = score('Cumsum', [scan([2, 256], -1)], task=only_last)
        self.assertEqual(result['design_breakdown']['behavior'], 20)
        self.assertEqual(result['components']['verification'], 30)
        self.assertEqual(score('Cumsum', [scan([8], -1)], task=only_last)['components']['verification'], 0)

    def test_missing_or_restricted_parameters_never_earn_extra_credit(self):
        for op, names, param, risk in [
            ('Addcmul', ['self', 'tensor1', 'tensor2'], self.entry('value', 'scalar', values=[[0, 1]]), 'negative_scale'),
            ('L1Loss', ['self', 'target'], self.entry('reduction', 'attr', ['int'], values=[0]), 'large_reduction')
        ]:
            args = [self.entry(n) for n in names]
            for extra in ([], [param]):
                with self.subTest(op=op, extra=extra):
                    task = self.freeze(op, args + extra)
                    self.assertEqual(task['coverage']['verification_weights'],
                                     dict(cross_broadcast=15, rank_expansion=15))
                    row = [tensor(names[0], [16, 1])] + [tensor(n, [16]) for n in names[1:]]
                    row.append(attr(param['name'], -1 if op == 'Addcmul' else 1))
                    result = score(op, [row], task=task)
                    self.assertEqual(result['components']['verification'], 30)
                    self.assertNotIn(risk, result['verification_evidence'])
        args = [self.entry(n) for n in ('self', 'tensor1', 'tensor2')]
        args[-1]['dtypes']['values'] = ['int64']
        self.assertNotIn('small_divisor', self.freeze('Addcdiv', args)['coverage']['verification_weights'])

    def test_empty_verification_dimension_excludes_operator_from_pool(self):
        slug = 'ops-math-v900-aclnnAbs'
        task = self.freeze('Abs', [self.entry('input', types=['uint8'])])
        self.assertNotIn('coverage', task)
        available = [t['slug'] for t in catalog.FIXED_TASKS] + [slug]
        self.assertEqual(catalog.independent_pool(available, self.root), [])
        with self.assertRaisesRegex(ValueError, '独立题'):
            catalog.select([slug], [], available, self.root)

    def test_size_bands_and_single_supported_risk(self):
        data = self.entry('input', types=['int32'])
        data['shapes']['max_length'] = 128
        task = self.freeze('Abs', [data])
        self.assertEqual(task['coverage']['verification_weights'], {'mixed_signs': 30})
        self.assertEqual(task['coverage']['scale_weights'], {'small': 10})
        result = score('Abs', [[tensor('input', [2], 'int32', [-2, 2])]], task=task)
        self.assertEqual(result['design_breakdown']['scale'], 10)
        self.assertEqual(result['components']['verification'], 0)

    def test_structural_risk_points_require_supported_counts_and_axes(self):
        tensor_list = self.entry('self', 'tensors', ranks=[2])
        tensor_list['tuple_numbers'] = dict(values=[2])
        task = self.freeze('Cat', [tensor_list, self.entry('dim', 'attr', ['int'], values=[0])])
        self.assertEqual(task['coverage']['verification_weights'], {'uneven_segments': 30})
        dims = self.entry('dims', 'attrs', ['int'], values=[-1])
        keep = self.entry('keepdim', 'attr', ['bool'], values=[True])
        task = self.freeze('ReduceSum', [self.entry('self'), dims, keep])
        self.assertEqual(task['coverage']['verification_weights'], {'long_reduction': 30})
        self.assertEqual([p['id'] for p in task['semantic_points']], ['keep_dimensions'])

    def test_restricted_grid_and_pool_parameters(self):
        size = self.entry('size', 'attrs', ['int'], values=[1, 3])
        size['tuple_numbers'] = dict(values=[4])
        flag = self.entry('alignCorners', 'attr', ['bool'], values=[False])
        grid = self.freeze('AffineGrid', [self.entry('theta', ranks=[3]), size, flag])
        self.assertEqual([p['id'] for p in grid['semantic_points']], ['align_corners_false'])
        self.assertEqual(grid['coverage']['verification_weights'], dict(multi_batch=15, unit_axis=15))
        self.assertEqual(grid['coverage']['scale_weights'], {'small': 10})
        output = self.entry('outputSize', 'attrs', ['int'], values=[1])
        output['tuple_numbers'] = dict(values=[3])
        pool = self.freeze('AdaptiveAvgPool3d', [self.entry('input', ranks=[4]), output])
        self.assertEqual([p['id'] for p in pool['semantic_points']], ['even_bins'])
        self.assertEqual(pool['coverage']['verification_weights'], dict(strong_downsample=15, partial_downsample=15))
