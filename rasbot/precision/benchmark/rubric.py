"""Bind the independent benchmark's behavior checks to a specific task interface."""
from math import inf
import yaml
from . import structural
from .design import NORMAL_MIN
from .independent import FAMILY, LARGE


SCHEMA = '01_generate/interfaces/operator_schema.atk.yaml'


def derive(folder, profile):
    try:
        schema = yaml.safe_load((folder / SCHEMA).read_text(encoding='utf-8-sig'))
    except (FileNotFoundError, NotADirectoryError, UnicodeError, yaml.YAMLError):
        return {}
    except OSError as error:
        raise ValueError(f'无法读取独立验证算子的 ATK 接口文件 {folder / SCHEMA}：{error}') from error
    operator, behavior, names = profile
    if not isinstance(schema, dict) or str(schema.get('aclnn_name')).removeprefix('aclnn') != operator:
        return {}
    inputs = schema.get('inputs')
    if not isinstance(inputs, list):
        return {}
    declared = {entry['name']: entry for entry in inputs if isinstance(entry, dict)
                and isinstance(entry.get('name'), str)}
    bound = {name: entry for name, entry in declared.items() if entry.get('required') is True}
    for name in names:
        if sum(isinstance(entry, dict) and entry.get('name') == name for entry in inputs) != 1:
            return {}
    types = ('tensor', 'attrs', 'attr') if behavior == 'alignment' else ('tensor',) * len(names)
    types = structural.TYPES.get(behavior, types)
    if any(bound.get(name, {}).get('type') != kind for name, kind in zip(names, types)):
        return {}
    source = f'{folder.name}/{SCHEMA}#' + ','.join(names)
    points = behavior_points(behavior, names, bound, source)
    dtypes = [t for t in structural.values(bound[names[0]], 'dtypes') if isinstance(t, str) and t in FAMILY]
    if not points or not dtypes:
        return {}
    checks, scales = applicable(operator, names, declared, points[0], dtypes)
    if not checks or not scales:
        return {}
    coverage = dict(operator=operator, primary=names[0], dtypes=dtypes,
                    verification_weights={key: 30 / len(checks) for key in checks},
                    scale_weights={key: 10 / len(scales) for key in scales})
    return dict(semantic_points=points, coverage=coverage)


def behavior_points(behavior, names, bound, source):
    if behavior in structural.MODES:
        points = structural.bind(behavior, names, bound, source)
        if behavior == 'concatenate':
            lo, hi = dimension_bounds(bound[names[0]])
            if lo == hi:
                points = [p for p in points if p['id'] == 'equal_extents']
        return points
    if behavior == 'sign':
        signs = signs_for(bound[names[0]])
        return [dict(id=f'{names[0]}_{sign}', input_name=names[0], sign=sign, source=source)
                for sign in signs]
    if behavior == 'broadcast':
        ranks = [set(tensor_ranks(bound[n])) for n in names]
        if not all(ranks):
            return []
        bounds = [dimension_bounds(bound[n]) for n in names]
        kinds = []
        if set.intersection(*ranks) and max(lo for lo, _ in bounds) <= min(hi for _, hi in bounds):
            kinds.append('same_shape')
        if any(hi > 1 and any(j != i and (lo == 1 or min(ranks[j]) < max(ranks[i]))
                              for j, (lo, _) in enumerate(bounds)) for i, (_, hi) in enumerate(bounds)):
            kinds.append('broadcast')
        return [dict(id=kind, shape_relation=kind, inputs=list(names), source=source) for kind in kinds]
    sizes = [n for n in (4, 5) if n in structural.values(bound['size'], 'tuple_numbers')]
    values = structural.values(bound['alignCorners'], 'ranges', 'valid')
    if not sizes or structural.values(bound['alignCorners'], 'dtypes') != ['bool']:
        return []
    return [dict(id=f'align_corners_{str(v).lower()}', input_name='alignCorners',
                 attr_value=v, size_lengths=sizes, source=source) for v in (False, True) if any(flag is v for flag in values)]


def numeric_ranges(entry, *keys):
    """Unspecified ranges impose no extra restriction on the frozen rubric."""
    values = structural.values(entry, *keys)
    if not values:
        return [(-inf, inf)]
    spans = []
    for value in values:
        if isinstance(value, list) and len(value) == 2:
            lo, hi = value
        else:
            lo = hi = value
        try:
            if float(lo) <= float(hi):
                spans.append((float(lo), float(hi)))
        except (TypeError, ValueError, OverflowError):
            continue
    return spans


def signs_for(entry):
    types = structural.values(entry, 'dtypes')
    real = [t for t in types if isinstance(t, str) and t in FAMILY and FAMILY[t] != 'complex']
    if not real:
        return []
    spans = numeric_ranges(entry, 'ranges', 'valid')
    signs = []
    if any(t not in ('bool', 'uint8') for t in real) and any(lo < 0 for lo, hi in spans):
        signs.append('negative')
    if any(lo <= 0 <= hi for lo, hi in spans):
        signs.append('zero')
    if any(hi > 0 for lo, hi in spans):
        signs.append('positive')
    return signs


def supports_small_float(entry):
    if not any(isinstance(t, str) and t in NORMAL_MIN for t in structural.values(entry, 'dtypes')):
        return False
    return any((lo <= 1/64 and hi > 0) or (hi >= -1/64 and lo < 0)
               for lo, hi in numeric_ranges(entry, 'ranges', 'valid'))


def tensor_ranks(entry):
    return [r for r in structural.values(entry, 'shapes', 'dim_numbers') if type(r) is int and 1 <= r <= 8]


def dimension_bounds(entry):
    spans = [(max(1, lo), hi) for lo, hi in numeric_ranges(entry, 'shapes', 'dim_values') if hi >= 1]
    return min((lo for lo, _ in spans), default=1), max((hi for _, hi in spans), default=0)


def applicable(op, names, inputs, rule, dtypes):
    """Bind risk and scale weights to interface constraints before either arm runs."""
    tensor = inputs[names[0]]
    ranks = tensor_ranks(tensor) or range(1, 9)
    lo, hi = dimension_bounds(tensor)
    minimum, maximum = lo ** min(ranks), hi ** max(ranks)
    shapes = tensor.get('shapes')
    limit = shapes.get('max_length') if isinstance(shapes, dict) else None
    if type(limit) is int:
        maximum = min(maximum, limit)
    if op in ('Cumsum', 'Cummax', 'Cat', 'ReduceSum'):
        axes = structural.allowed_axes(rule['ranks'], rule['spans'])
    if op == 'Abs':
        signs = signs_for(tensor)
        checks = dict(mixed_signs='negative' in signs and 'positive' in signs and maximum >= 2,
                      near_zero=supports_small_float(tensor),
                      complex_input=any(FAMILY[t] == 'complex' for t in dtypes))
    elif op in ('Cumsum', 'Cummax'):
        long_axis = min(hi, maximum) >= LARGE
        if hi <= 1:
            return [], []
        minimum = max(2, minimum)
        checks = dict(long_contiguous=long_axis and any(d == r-1 or lo == 1 for r, d in axes),
                      long_strided=long_axis and maximum >= 2 * LARGE and any(d < r-1 for r, d in axes))
        if op == 'Cumsum':
            checks['low_precision_long'] = long_axis and any(FAMILY[t] == 'low_precision' for t in dtypes)
        else:
            checks['tied_maxima'] = maximum >= 2
    elif op in ('Addcmul', 'Addcdiv', 'L1Loss'):
        ranks = [tensor_ranks(inputs[n]) for n in names]
        bounds = [dimension_bounds(inputs[n]) for n in names]
        minimum = max(lo ** min(rs) for (lo, _), rs in zip(bounds, ranks))
        rank = max(map(max, ranks))
        largest = max(hi for _, hi in bounds)
        maximum = largest ** rank
        expandable = sum(lo == 1 or min(rs) < rank for (lo, _), rs in zip(bounds, ranks))
        checks = dict(cross_broadcast=expandable >= 2 and largest > 1 and (rank >= 2 or len(names) >= 3),
                      rank_expansion=len(set().union(*ranks)) > 1 and largest > 1)
        if op == 'Addcmul':
            value = inputs.get('value', {})
            checks['negative_scale'] = value.get('type') == 'scalar' and 'negative' in signs_for(value)
        elif op == 'Addcdiv':
            checks['small_divisor'] = supports_small_float(inputs['tensor2'])
        else:
            reduction = inputs.get('reduction', {})
            spans = numeric_ranges(reduction, 'ranges', 'valid')
            checks['large_reduction'] = (maximum >= LARGE and reduction.get('type') == 'attr'
                                         and any(a <= n <= b for a, b in spans for n in (1, 2)))
    elif op == 'Cat':
        counts = rule['counts']
        minimum *= min(counts)
        maximum *= max(counts)
        checks = dict(multiple_seams=max(counts) >= 3,
                      inner_axis=hi > 1 and any(0 < d < r-1 for r, d in axes),
                      uneven_segments=hi >= 4 * lo)
    elif op == 'ReduceSum':
        lengths = structural.values(inputs['dims'], 'tuple_numbers')
        count = max((n for n in lengths if type(n) is int), default=max(ranks))
        n_axes = min(count, max(sum(rank == r for rank, _ in axes) for r in ranks))
        minimum = max(minimum, 2)
        checks = dict(multi_axis=n_axes >= 2 and hi > 1,
                      strided_reduction=hi > 1 and any(d < r-1 for r, d in axes),
                      long_reduction=min(maximum, hi ** n_axes) >= LARGE)
    elif op == 'AffineGrid':
        spans = numeric_ranges(inputs['size'], 'ranges', 'valid')
        smallest = min((max(1, a) for a, b in spans if b >= 1), default=inf)
        largest = max((b for a, b in spans), default=0)
        nonunit = min((max(2, a) for a, b in spans if b >= 2), default=inf)
        minimum = nonunit * smallest ** (min(rule['size_lengths']) - 2)
        maximum = largest ** (max(rule['size_lengths']) - 1)
        checks = dict(multi_batch=largest >= 2, unit_axis=smallest == 1 and largest >= 2,
                      unequal_axes=largest > nonunit)
    elif op == 'AdaptiveAvgPool3d':
        target = min(max(1, a) for a, b in rule['spans'] if b >= 1)
        minimum = max(minimum, (target + 1) * target ** 2)
        nonunit = min((max(2, a) for a, b in rule['spans'] if b >= 2), default=inf)
        checks = dict(multi_remainder=hi > nonunit and maximum >= (nonunit + 1) ** 2 * target,
                      strong_downsample=hi >= 4 * target and maximum >= 4 * target ** 3,
                      partial_downsample=hi > target and any(a <= hi and b >= lo for a, b in rule['spans']))
    else:
        return [], []
    if minimum > maximum:
        return [], []
    scales = [name for name, valid in (('small', minimum < LARGE), ('large', maximum >= LARGE)) if valid]
    return [name for name, valid in checks.items() if valid], scales
