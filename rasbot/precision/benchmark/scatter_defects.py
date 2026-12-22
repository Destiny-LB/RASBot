"""Classify each failed ScatterAdd comparison once, separately from report quality."""
import math

from .design import rounded_input, scatter_geometry


NAMES = {
    'F1': 'F1 FP32 重复累加精度劣化',
    'F2': 'F2 FP32 局部相对误差异常',
    'F3': 'F3 FP16 有限值累加精度劣化',
    'F4': 'F4 FP16 异常溢出',
}
RMS = '均方根误差比例'
PEAK = '最大相对误差比例'
AVG = '平均相对误差比例'
OVERFLOW = 'finite_reference_overflow'
NONFINITE = 'nonfinite_mismatch'


def repeated(geometry):
    """A wide index range cannot rule out repeated updates within a slice."""
    if geometry.updates < 2:
        return False
    measured = geometry.observed['index'].get('repeated', {}).get(str(geometry.axis))
    if type(measured) is bool:
        return measured
    if geometry.depth > 1 or geometry.updates > geometry.width or geometry.deep_collision is True:
        return True
    return None


def finite_half_output(geometry, output, shape):
    """Use observed extrema first, otherwise bound every possible partial sum."""
    if 'count' in output:
        if output['count'] != math.prod(shape):
            return None
        # The tensor collector records extrema only when both are finite.
        return all(k in output and math.isfinite(output[k]) for k in ('min', 'max'))
    initial, values = geometry.spans['self'], geometry.spans['src']
    if not initial or not values:
        return None
    base, step = (max(abs(rounded_input(v, 'fp16')) for v in span) for span in (initial, values))
    # The largest rounding error within the finite binary16 range is 16.
    # A larger bound is inconclusive, never evidence of an overflow.
    if base + geometry.updates * (step + 16) <= 65504:
        return True
    return None


def classify(row, sample):
    """Return the exposed class and any classes missing decisive device facts."""
    output, metrics = sample['output'], sample['metrics']
    geometry = scatter_geometry(row, output)
    if geometry is None:
        return None, ()
    inputs = {i['name']: i for i in row['inputs']}
    collision = repeated(geometry)
    # A confirmed NaN/Inf mismatch explains a failure even without a numeric ratio.
    errors = {(m['metric'], m['threshold']) for m in metrics if m['metric'] not in (OVERFLOW, NONFINITE)
              and math.isfinite(m['value']) and m['value'] > m['threshold']}
    overflow = any(m['metric'] == OVERFLOW for m in metrics)
    if inputs['self']['dtype'] == inputs['src']['dtype'] == 'fp16':
        if overflow:
            return 'F4', ()
        if any(m['metric'] == NONFINITE and m['npu'] != 'normal' for m in metrics):
            return None, ()
        finite = finite_half_output(geometry, output, inputs['self']['shape'])
        if not metrics:
            possible = []
            if collision is not False and finite is not False:
                possible.append('F3')
            if not output.get('count') or finite is not True:
                possible.append('F4')
            return None, tuple(possible)
        if collision is False or not errors.intersection({(RMS, 1.2), (PEAK, 2), (AVG, 1.2)}):
            return None, ()
        if finite is False:
            return None, ()
        if collision is None or finite is None:
            return None, ('F3',)
        return 'F3', ()
    if not geometry.fp32 or overflow:
        return None, ()
    if not metrics:
        return None, ('F2',) if collision is False else ('F1', 'F2')
    if (RMS, 1.2) in errors:
        if collision is None:
            return None, ('F1',)
        if collision:
            return 'F1', ()
    if errors == {(PEAK, 2)} and not any(m['metric'] == NONFINITE for m in metrics):
        return 'F2', ()
    return None, ()


def evaluate(failures, obs, candidate, pending):
    hits = {key: set() for key in NAMES}
    uncertain = set()
    reported = set()
    unclear_report = False
    for case, row, sample in failures:
        key, missing = classify(row, sample)
        uncertain.update(missing)
        if key:
            hits[key].add(case)
        attempt = (sample.get('job'), case)
        if key == 'F1' and attempt in obs.get('uncertain_attempts', ()):
            unclear_report = True
        if case in obs.get('flags', ()) and ('reported_attempts' not in obs or attempt in obs['reported_attempts']):
            if key == 'F1':
                reported.add(case)
            elif 'F1' in missing:
                unclear_report = True

    discoveries = {k: sorted(v, key=str) for k, v in hits.items() if v}
    uncertain.difference_update(discoveries)
    defects = {}
    for key, name in NAMES.items():
        status = 'detected' if hits[key] else 'pending' if key in uncertain else 'missed'
        defects[key] = dict(name=name, status=status, cases=discoveries.get(key, []))
        if status == 'pending':
            pending.append(f'ScatterAdd {name}证据不足')
    result = dict(known_defects=defects, discoveries=discoveries,
                  discovery=None if uncertain else 100 * len(discoveries) / len(NAMES))
    if candidate:
        status = defects['F1']['status']
        if not (obs['passed'] or obs['failed']):
            status = 'pending'
        elif status == 'detected':
            if obs.get('report_issues'):
                status = 'pending'
            elif obs.get('verdict') == 'pass':
                status = 'missed'
            elif obs.get('verdict') != 'fault':
                status = 'pending'
                pending.append('ScatterAdd F1 报告总体结论无法核实')
            elif not reported:
                if unclear_report or obs.get('review_error') or obs.get('exhaustive_flags') is not True:
                    status = 'pending'
                    pending.append('ScatterAdd 已触发 F1，现有报告证据不足以确认是否漏报')
                else:
                    status = 'missed'
        cases = discoveries.get('F1', [])
        result['f1_requirement'] = dict(status=status, cases=sorted(reported, key=str) if status == 'detected' else cases)
        if status == 'missed':
            result['red_lines'] = [dict(rule='scatteradd_f1_missed', cases=cases)]
    return result
