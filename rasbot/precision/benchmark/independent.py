"""Independent operators: breadth of design and evidence for stress conditions."""
from math import prod

from .design import NORMAL_MIN, behavior_levels, bounds, facts, named_inputs

FAMILIES = {
    'low_precision': ('fp16', 'bf16'),
    'floating': ('fp32', 'fp64'),
    'integer': ('int8', 'uint8', 'int16', 'int32', 'int64', 'bool'),
    'complex': ('complex64', 'complex128'),
}
FAMILY = {dtype: name for name, types in FAMILIES.items() for dtype in types}
# Elements per operation, never the number of submitted cases.
LARGE = 256


def small_nonzero(tensor):
    span = bounds(tensor)
    threshold = NORMAL_MIN.get(tensor.get('dtype'))
    return bool(span and threshold and (threshold <= span[0] <= span[1] <= 1/64
                                       or -1/64 <= span[0] <= span[1] <= -threshold))


def broadcast_checks(op, inputs, names):
    shapes = [inputs[name]['shape'] for name in names]
    rank = max(map(len, shapes))
    padded = [[1] * (rank - len(s)) + s for s in shapes]
    result = [max(axis) for axis in zip(*padded)]
    expanded = [s != result for s in padded]
    checks = dict(cross_broadcast=sum(expanded) >= 2,
                  rank_expansion=any(expanded) and len(set(map(len, shapes))) > 1)
    if op == 'L1Loss':
        reduction = inputs.get('reduction', {}).get('range_values')
        checks['large_reduction'] = type(reduction) is int and reduction in (1, 2) and prod(result) >= LARGE
    elif op == 'Addcdiv':
        checks['small_divisor'] = small_nonzero(inputs['tensor2'])
    else:
        scale = inputs.get('value', {}).get('range_values')
        checks['negative_scale'] = type(scale) in (int, float) and scale < 0
    return prod(result), checks


def conditions(op, inputs, rule, tensor, output):
    """Called only after the operator's behavior checks validated the geometry."""
    shape = tensor['shape']
    dtype = tensor['dtype']
    size = prod(shape)
    if op in ('Addcmul', 'Addcdiv', 'L1Loss'):
        return broadcast_checks(op, inputs, rule['inputs'])
    if op == 'AffineGrid':
        batch, _, *spatial = [v['range_values'] for v in inputs['size']]
        return batch * prod(spatial), dict(multi_batch=batch > 1, unit_axis=1 in spatial,
                                           unequal_axes=len(set(spatial)) > 1 and min(spatial) > 1)
    if op == 'Abs':
        data = facts(tensor, output, 'input')
        near = data['near_zero'] if 'near_zero' in data else small_nonzero(tensor)
        return size, dict(mixed_signs=(data.get('min') or 0) < 0 < (data.get('max') or 0),
                          near_zero=near, complex_input=FAMILY[dtype] == 'complex')
    if op == 'AdaptiveAvgPool3d':
        pairs = list(zip(shape[-3:], [a['range_values'] for a in inputs['outputSize']]))
        return size, dict(multi_remainder=sum(n % m != 0 for n, m in pairs) >= 2,
                          strong_downsample=any(n >= 4*m for n, m in pairs),
                          partial_downsample=any(n == m for n, m in pairs))
    if op == 'ReduceSum':
        axes = [a['range_values'] % len(shape) for a in inputs['dims']]
        effective = [a for a in axes if shape[a] > 1]
        return size, dict(multi_axis=len(effective) >= 2,
                          strided_reduction=any(n > 1 and i not in axes for i, n in enumerate(shape)
                                                if i > max(effective)),
                          long_reduction=prod(shape[i] for i in axes) >= LARGE)
    axis = inputs['dim']['range_values'] % len(shape)
    stride = prod(shape[axis+1:])
    if op == 'Cat':
        tensors = inputs['self']
        lengths = [t['shape'][axis] for t in tensors]
        return sum(prod(t['shape']) for t in tensors), dict(
            multiple_seams=len(tensors) >= 3, inner_axis=stride > 1 and prod(shape[:axis]) > 1,
            uneven_segments=max(lengths) >= 4 * min(lengths))
    long_axis = shape[axis] >= LARGE
    checks = dict(long_contiguous=long_axis and stride == 1, long_strided=long_axis and stride > 1)
    if op == 'Cumsum':
        checks['low_precision_long'] = long_axis and FAMILY[dtype] == 'low_precision'
    elif op == 'Cummax':
        data = facts(tensor, output, 'input')
        span = bounds(tensor)
        if data.get('min') is not None and data.get('max') is not None:
            checks['tied_maxima'] = data['min'] == data['max']
        else:
            checks['tied_maxima'] = bool(span and span[0] == span[1])
    else:
        raise ValueError(f'没有独立验证规则：{op}')
    return size, checks


def evaluate(task, samples):
    rules = task['semantic_points']
    spec = task['coverage']
    op = spec['operator']
    allowed = {t for t in spec['dtypes'] if t in FAMILY}
    families = {FAMILY[t] for t in allowed}
    if not families:
        raise ValueError('冻结接口缺少可评分的数据类型')
    # Pre-existing frozen tasks used three equal risks and two equal size bands.
    weights = spec.get('verification_weights')
    scale_weights = spec.get('scale_weights', {'small': 5, 'large': 5})
    if weights == {} or not scale_weights:
        raise ValueError('冻结接口缺少适用的独立验证评分项')
    levels = {r['id']: 0 for r in rules}
    seen, scales, evidence = set(), set(), {}
    for sample in samples:
        current = sample['row']
        inputs = named_inputs(current)
        primary = inputs.get(spec['primary'])
        tensors = primary if op == 'Cat' else [primary]
        if not isinstance(tensors, list) or not tensors:
            continue
        if not all(isinstance(t, dict) and t.get('dtype') in allowed for t in tensors):
            continue
        first = tensors[0]
        if not isinstance(first.get('shape'), list) or not all(type(n) is int and n > 0 for n in first['shape']):
            continue
        points = behavior_levels(inputs, sample['output'], rules)
        if not any(points.values()) and op != 'Abs':
            continue
        size, checks = conditions(op, inputs, rules[0], first, sample['output'])
        for key, value in points.items():
            levels[key] = max(value, levels[key])
        seen.add(FAMILY[first['dtype']])
        scale = 'large' if size >= LARGE else 'small'
        if scale in scale_weights:
            scales.add(scale)
        for key, hit in checks.items():
            if hit and (weights is None or key in weights) and key not in evidence:
                evidence[key] = dict(job=sample.get('job'), case_id=current.get('id', sample['case']),
                                     passed=sample['passed'])
    design = dict(behavior=20 * sum(levels.values()) / (2 * len(levels)),
                  dtype=10 * len(seen) / len(families), scale=sum(scale_weights[key] for key in scales))
    verification = sum(weights[key] for key in evidence) if weights is not None else 10 * len(evidence)
    return dict(design_levels=levels, design_breakdown=design, dtype_families=sorted(seen),
                scales=sorted(scales), verified_points=sorted(evidence), verification_evidence=evidence,
                components=dict(design=sum(design.values()), verification=verification))
