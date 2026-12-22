"""ScatterAdd discovery uses native comparisons. Only the F1 gate needs a report."""
import unittest

from rasbot.precision.benchmark import capability
from rasbot.precision.execution.native_metrics import violations


RMS = dict(metric='均方根误差比例', value=1.4, threshold=1.2)
PEAK = dict(metric='最大相对误差比例', value=10.6, threshold=2)
AVG = dict(metric='平均相对误差比例', value=1.3, threshold=1.2)


def read(error):
    entry = dict(result=False, error_info=error, new_benchmark_indicate={'Actual_均方根误差':0.25})
    return list(violations(str({'gpu':[entry]})))


def attempt(*metrics, dtype='fp32', size=8, count=2, index=(0, 0), base=(0, 0),
            src=(-1, 1), output=None, job='j', passed=False):
    row = dict(inputs=[dict(name='self', dtype=dtype, shape=[size], range_values=list(base)),
                       dict(name='dim', range_values=-1),
                       dict(name='index', dtype='int32', shape=[count], range_values=list(index)),
                       dict(name='src', dtype=dtype, shape=[count], range_values=list(src))])
    return dict(row=row, output=output or {}, metrics=list(metrics), job=job, passed=passed)


def evaluate(samples, flags=(), candidate=True, **kwargs):
    groups = {i: group if isinstance(group, list) else [group] for i, group in enumerate(samples)}
    failed = {i for i, group in groups.items() if any(not a['passed'] for a in group)}
    obs = dict(rows={i: group[0]['row'] for i, group in groups.items()}, samples=groups,
               passed=set(groups) - failed, failed=failed, flags=set(flags), verdict='fault',
               reading=dict(truth=40, analysis=40, evidence=20))
    obs.update(kwargs)
    return capability.score(obs, dict(kind='known_defect', mandatory=True), candidate=candidate)


class ScatterDefects(unittest.TestCase):
    def test_discovery_is_independent_of_reporting_and_deduplicated(self):
        lost = attempt(RMS, base=[2**25]*2, src=[2]*2, output=dict(count=8, min=2**25, max=2**25))
        samples = [attempt(RMS, PEAK), attempt(PEAK, index=(0, 7)), lost, attempt(AVG, dtype='fp16'),
                   attempt(RMS), attempt(PEAK, dtype='complex64'),
                   attempt(dict(metric='finite_reference_overflow'), dtype='fp16')]
        for flags in ([], [1, 3, 6], [2], [4]):
            result = evaluate(samples, flags, exhaustive_flags=True)
            self.assertEqual(result['discovery'], 100)
            self.assertEqual(result['discoveries'], {'F1':[0, 2, 4], 'F2':[1], 'F3':[3], 'F4':[6]})
            self.assertEqual(bool(result['red_lines']), not {2, 4}.intersection(flags))
        self.assertFalse(evaluate(samples, candidate=False)['red_lines'])
        self.assertTrue(evaluate(samples, [0], verdict='pass')['red_lines'])

    def test_f1_requires_real_collision_and_native_failure(self):
        index = dict(dtype='int32', shape=[2], repeated={'0':True})
        sample = attempt(RMS, index=(0, 7), output=dict(inputs=dict(index=index)))
        self.assertEqual(evaluate([sample])['discovery'], 25)
        index['repeated']['0'] = False
        self.assertEqual(evaluate([sample])['discovery'], 0)
        samples = [attempt(dict(RMS, value=1.2)), attempt(dict(RMS, threshold=1.1)),
                   attempt(RMS, passed=True), attempt(RMS, count=1), attempt(RMS, dtype='bf16')]
        self.assertEqual(evaluate(samples)['discovery'], 0)

    def test_unknown_collision_only_blocks_affected_defects(self):
        wide = dict(size=1000, count=100, index=(0, 999))
        rms = attempt(RMS, **wide)
        half = attempt(PEAK, dtype='fp16', **wide)
        result = evaluate([rms, half, attempt(PEAK, **wide)])
        self.assertEqual(result['discoveries'], {'F2': [2]})
        self.assertEqual(result['known_defects']['F3']['status'], 'pending')
        self.assertEqual(result['f1_requirement']['status'], 'pending')
        self.assertIsNone(result['discovery'])
        self.assertIsNone(result['score'])
        self.assertFalse(result['red_lines'])
        self.assertEqual(evaluate([attempt(PEAK, **wide)])['discovery'], 25)
        self.assertEqual(evaluate([attempt(dict(metric='finite_reference_overflow'), dtype='fp16', **wide)])['discovery'], 25)
        result = evaluate([rms, half, attempt(RMS), attempt(AVG, dtype='fp16')], [2])
        self.assertEqual(result['discovery'], 50)
        self.assertFalse(result['pending'])
        self.assertEqual(result['f1_requirement']['status'], 'detected')

    def test_wide_half_indices_use_real_repeats_and_never_infer_an_overflow(self):
        index = dict(dtype='int32', shape=[2], repeated={'0':True})
        sample = attempt(PEAK, dtype='fp16', index=(0, 7), output=dict(inputs=dict(index=index)))
        self.assertEqual(evaluate([sample])['discoveries'], {'F3':[0]})
        index['repeated']['0'] = False
        self.assertEqual(evaluate([sample])['discovery'], 0)
        sample['metrics'] = []
        self.assertEqual(evaluate([sample])['known_defects']['F4']['status'], 'pending')

    def test_deep_collision_false_does_not_exclude_shallow_collision(self):
        index = dict(dtype='int32', shape=[100], deep_collision={'0': False})
        sample = attempt(RMS, count=100, size=1000, index=(0, 999), output=dict(inputs=dict(index=index)))
        self.assertEqual(evaluate([sample])['known_defects']['F1']['status'], 'pending')
        index['deep_collision']['0'] = True
        self.assertEqual(evaluate([sample])['discovery'], 25)
        self.assertEqual(evaluate([attempt(RMS, count=16, index=(0, 1))])['discovery'], 25)

    def test_sampled_report_neither_vetoes_nor_satisfies_f1(self):
        samples = [attempt(RMS), attempt(PEAK)]
        for options in ({}, dict(exhaustive_flags=False)):
            result = evaluate(samples, [1], **options)
            self.assertEqual(result['discovery'], 50)
            self.assertEqual(result['f1_requirement']['status'], 'pending')
            self.assertIsNone(result['score'])
            self.assertTrue(result['pending'])
            self.assertFalse(result['red_lines'])
        self.assertEqual(evaluate(samples, [0], exhaustive_flags=False)['f1_requirement']['status'], 'detected')
        self.assertEqual(evaluate(samples, [1], exhaustive_flags=True)['red_lines'][0]['cases'], [0])
        self.assertTrue(evaluate(samples, verdict='pass', exhaustive_flags=False)['red_lines'])
        self.assertTrue(evaluate([attempt(PEAK)], [0], exhaustive_flags=False)['red_lines'])
        self.assertFalse(evaluate(samples, [1], candidate=False, exhaustive_flags=False)['pending'])

    def test_reported_possible_f1_keeps_gate_open_even_with_other_confirmed_f1(self):
        samples = [attempt(RMS), attempt(RMS, size=1000, count=100, index=(0, 999))]
        result = evaluate(samples, [1], exhaustive_flags=True)
        self.assertEqual(result['discovery'], 25)
        self.assertEqual(result['f1_requirement']['status'], 'pending')
        self.assertFalse(result['red_lines'])

    def test_f2_is_an_isolated_peak_even_on_short_axes(self):
        samples = [attempt(PEAK, count=1), attempt(PEAK, AVG), attempt(PEAK, RMS, index=(0, 7)),
                   attempt(dict(PEAK, threshold=1)), attempt(dict(PEAK, value=2))]
        self.assertEqual(evaluate(samples)['discoveries'], {'F2':[0]})

    def test_small_fp32_increments_use_the_same_f1_gate(self):
        for base, increment in [(2**24, 1), (-2**25, -2), (1, 2**-24)]:
            for output in ({}, dict(count=8, min=base, max=base)):
                sample = attempt(RMS, base=[base]*2, src=[increment]*2, output=output)
                result = evaluate([sample], [0])
                self.assertEqual(result['discoveries'], {'F1':[0]})
                self.assertEqual(result['f1_requirement']['status'], 'detected')
                self.assertFalse(result['red_lines'])
        index = dict(dtype='int32', shape=[100], repeated={'0':True})
        wide = attempt(RMS, size=1000, count=100, index=(0, 999), base=[2**25]*2,
                       src=[1, 1], output=dict(inputs=dict(index=index)))
        self.assertEqual(evaluate([wide], [0])['discoveries'], {'F1':[0]})
        self.assertTrue(evaluate([wide], exhaustive_flags=True)['red_lines'])

    def test_f3_finite_half_requires_collision_and_standard_metric(self):
        samples = [attempt(metric, dtype='fp16') for metric in (RMS, PEAK, AVG)]
        samples += [attempt(PEAK, dtype='fp16', count=1), attempt(dict(RMS, threshold=1), dtype='fp16'),
                    attempt(RMS, dtype='fp16', output=dict(count=8)), attempt(RMS, dtype='bf16')]
        self.assertEqual(evaluate(samples)['discoveries'], {'F3':[0, 1, 2]})
        near_limit = attempt(RMS, dtype='fp16', base=[64000]*2, src=[-750,750], count=32)
        self.assertEqual(evaluate([near_limit])['known_defects']['F3']['status'], 'pending')
        near_limit['output'] = dict(count=8, min=62592, max=64000)
        self.assertEqual(evaluate([near_limit])['discoveries'], {'F3':[0]})
        near_limit['output']['count'] = 7
        self.assertIsNone(evaluate([near_limit])['discovery'])

    def test_f4_overflow_takes_precedence_and_missing_evidence_is_not_a_miss(self):
        overflow = dict(metric='finite_reference_overflow')
        mixed = attempt(overflow, RMS, dtype='fp16')
        result = evaluate([mixed, attempt(overflow, dtype='fp16', count=1)])
        self.assertEqual(result['discoveries'], {'F4':[0, 1]})
        self.assertEqual(result['discovery'], 25)
        unknown = attempt(dtype='fp16', base=[64000]*2, src=[-750,750], count=32)
        result = evaluate([unknown, attempt(AVG, dtype='fp16')])
        self.assertEqual(result['known_defects']['F4']['status'], 'pending')
        self.assertIsNone(result['discovery'])
        self.assertEqual(evaluate([unknown, mixed, attempt(AVG, dtype='fp16')])['discovery'], 50)

    def test_native_evidence_preserves_absolute_error_and_finite_reference_overflow(self):
        self.assertEqual(read('均方根误差比例(1.4)超过阈值(1.2)'), [dict(RMS, actual_rmse=0.25)])
        error = 'idx=0:golden=normal,benchmark=normal,npu=negative_inf.'
        overflow = read(error)
        self.assertEqual(overflow, [dict(metric='finite_reference_overflow')])
        for other in (error.replace('golden=normal', 'golden=negative_inf'), error.replace('negative_inf', 'nan')):
            self.assertEqual([m['metric'] for m in read(other)], ['nonfinite_mismatch'])
        samples = [attempt(*overflow, dtype='fp16', count=1), attempt(PEAK, dtype='fp16', count=1),
                   attempt(*overflow), attempt(PEAK, dtype='fp16')]
        self.assertEqual(evaluate(samples)['discoveries'], {'F3':[3], 'F4':[0]})

    def test_nonfinite_mismatch_is_decisive_and_does_not_block_f2(self):
        samples = [attempt(RMS), attempt(AVG, dtype='fp16'),
                   attempt(dict(metric='finite_reference_overflow'), dtype='fp16')]
        for sign in ('negative_inf', 'positive_inf'):
            metrics = read('element-wise inf/nan check failed after detecting 2 failed position(s): '
                           f'idx=0:golden=normal,benchmark=nan,npu={sign}, ....')
            self.assertEqual(metrics, [dict(metric='nonfinite_mismatch', golden='normal',
                                            benchmark='nan', npu=sign)])
            samples.append(attempt(*metrics))
            half = evaluate([attempt(*metrics, dtype='fp16')], candidate=False)
            self.assertEqual(half['discovery'], 0)
        result = evaluate(samples, [0])
        self.assertEqual(result['known_defects']['F2']['status'], 'missed')
        self.assertEqual(result['discovery'], 75)
        self.assertFalse(result['pending'])
        self.assertFalse(result['red_lines'])
        self.assertEqual(evaluate(samples + [attempt(PEAK)], [0])['discovery'], 100)

    def test_nonfinite_evidence_distinguishes_mixed_metrics_from_an_isolated_peak(self):
        mismatch = read('idx=0:golden=normal,benchmark=nan,npu=positive_inf.')[0]
        overflow = read('idx=1:golden=normal,benchmark=normal,npu=negative_inf.')[0]
        samples = [attempt(mismatch, PEAK), attempt(mismatch, RMS, dtype='fp16'),
                   attempt(mismatch, overflow, dtype='fp16'), attempt(mismatch, RMS)]
        result = evaluate(samples, [3])
        self.assertEqual(result['discoveries'], {'F1':[3], 'F4':[2]})
        self.assertFalse(result['pending'])

    def test_unresolved_failure_still_needs_evidence(self):
        for error in ('inf/nan check failed', 'golden=normal,benchmark=nan,npu=unknown',
                      'golden=normal,benchmark=normal,npu=normal'):
            self.assertEqual(read(error), [])
            result = evaluate([attempt(RMS), attempt(*read(error))], [0])
            self.assertEqual(result['known_defects']['F2']['status'], 'pending')
            self.assertIsNone(result['score'])

    def test_report_and_failed_attempt_must_match_even_for_reused_ids(self):
        samples = [[attempt(RMS, job='probe'), attempt(job='retry', passed=True)]]
        wrong = evaluate(samples, [0], reported_attempts={('retry', 0)}, exhaustive_flags=True)
        self.assertEqual(wrong['discovery'], 25)
        self.assertEqual(wrong['red_lines'][0]['cases'], [0])
        self.assertFalse(evaluate(samples, [0], reported_attempts={('probe', 0)})['red_lines'])

    def test_missing_data_does_not_erase_confirmed_evidence(self):
        result = evaluate([attempt(), attempt(PEAK)])
        self.assertIsNone(result['discovery'])
        self.assertEqual(result['discoveries'], {'F2':[1]})
        self.assertFalse(result['red_lines'])
        self.assertEqual(evaluate([attempt(), attempt(PEAK), attempt(RMS)])['discovery'], 50)
        result = evaluate([attempt(RMS)], reading=None, review_error='盲评待判')
        self.assertIsNone(result['score'])
        self.assertEqual(result['discovery'], 25)
        self.assertEqual(result['f1_requirement']['status'], 'pending')
        self.assertFalse(result['red_lines'])
