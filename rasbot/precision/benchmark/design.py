"""Evidence levels per design point: absent, plausible input, verified comparison."""
import math
import struct
from typing import NamedTuple
from .structural import classify


class ScatterGeometry(NamedTuple):
    fp32: bool
    width: int
    updates: int
    depth: int
    axis: int
    observed: dict
    spans: dict

    @property
    def deep_collision(self):
        measured = self.observed['index'].get('deep_collision', {})
        return measured.get(str(self.axis), True if self.depth >= 32 else None)


def bounds(entry):
    values = entry.get('range_values')
    if (entry.get('outlier_values') or not isinstance(values, list) or len(values) != 2
            or not all(type(x) in (float, int) and math.isfinite(x) for x in values)
            or values[0] > values[1]):
        return None
    return values


def facts(entry, output, name):
    data = output.get('inputs', {}).get(name, {})
    return data if data.get('dtype') == entry['dtype'] and data.get('shape') == entry['shape'] else {}


def log_points(row, output, tolerance):
    entry, = row['inputs']
    if entry['name'] != 'input':
        raise ValueError('Log1p 输入与算子不符')
    scores = dict(near_zero=0, near_pole=0, tail=0)
    dtype = entry['dtype']
    width = {'fp16':2,'bf16':2,'fp32':4,'fp64':8}.get(dtype)
    n = math.prod(entry['shape'])
    if not width or not n:
        return scores
    data = facts(entry, output, 'input')
    span = bounds(entry)
    for key, lower, upper in [('near_zero',-1/64,1/64), ('near_pole',-1,-1+1/64)]:
        if data.get(key):
            scores[key] = 2
        elif key not in data and span:
            lo, hi = span
            touches_lower = hi >= lower if key == 'near_zero' else hi > lower
            if touches_lower and lo <= upper and (key != 'near_zero' or lo != 0 or hi != 0):
                scores[key] = 1
                # Require endpoints representable in the declared dtype. A range
                # crossing zero cannot prove a nonzero sample was materialized.
                inside_lower = lo >= lower if key == 'near_zero' else lo > lower
                if inside_lower and hi <= upper and (key != 'near_zero' or lo*hi > 0):
                    fmt = {'fp16':'e','fp32':'f','fp64':'d','bf16':'f'}[dtype]
                    raw = [struct.pack('>'+fmt, v) for v in span]
                    if all(struct.unpack('>'+fmt, b)[0] == v and (dtype != 'bf16' or b[-2:]==bytes(2))
                           for v,b in zip(span,raw)):
                        scores[key] = 2
    if n*width > 32 and n*width % 32:
        scores['tail'] = 1
        if 'tail_signal' in output:
            if output['tail_signal'] > tolerance:
                scores['tail'] = 2
        elif span:
            lo, hi = (rounded_input(value, dtype) for value in span)
            if (math.isfinite(hi) and -1 < lo <= hi and lo * hi > 0
                    and min(abs(math.log1p(lo)), abs(math.log1p(hi))) > tolerance):
                scores['tail'] = 2
    return scores


def rounded_input(value, dtype):
    fmt = {'fp16':'e', 'fp32':'f', 'fp64':'d', 'bf16':'f'}[dtype]
    try:
        raw = struct.pack('>' + fmt, value)
    except OverflowError:
        return math.copysign(math.inf, value)
    if dtype == 'bf16':
        bits = int.from_bytes(raw, 'big')
        # Round float32 to bfloat16, ties to even.
        raw = ((bits + 0x7fff + ((bits >> 16) & 1)) & 0xffff0000).to_bytes(4, 'big')
    return struct.unpack('>' + fmt, raw)[0]


def scatter_geometry(row, output):
    inputs = {i['name']:i for i in row['inputs']}
    base, index, src = (inputs[k] for k in ('self','index','src'))
    axis = inputs['dim']['range_values']
    if isinstance(axis,list) and len(axis)==2 and axis[0]==axis[1]:
        axis = axis[0]
    shape = base['shape']
    if type(axis) is not int or not -len(shape) <= axis < len(shape) or not math.prod(index['shape']):
        return None
    axis %= len(shape)
    width, updates = shape[axis], index['shape'][axis]
    observed = {k:facts(inputs[k],output,k) for k in ('self','index','src')}
    spans = {k:([v['min'],v['max']] if 'min' in v else bounds(inputs[k])) for k,v in observed.items()}
    idx = spans['index']
    buckets = idx[1]-idx[0]+1 if idx else width
    depth = math.ceil(updates/max(1,buckets))
    return ScatterGeometry(base['dtype'] == src['dtype'] == 'fp32', width, updates, depth, axis, observed, spans)


def scatter_points(row, output):
    levels = dict(small_updates=0, deep_wide=0, long_axis=0)
    geometry = scatter_geometry(row, output)
    if geometry is None:
        return levels
    fp32, width, updates, depth, _, observed, spans = geometry
    values, initial = spans['src'], spans['self']
    if fp32 and initial and values and updates >= 2:
        if initial[1] >= 2**24 and values[0] <= 1 <= values[1]:
            levels['small_updates'] = 1
            if initial == [2**24,2**24] and values == [1,1] and depth >= 2:
                levels['small_updates'] = 2
    actual = observed['src']
    if geometry.deep_collision and actual.get('max', 0) - actual.get('min', 0) >= 100:
        levels['deep_wide'] = 2
    elif updates >= 32 and values and max(map(abs, values)) >= 100:
        levels['deep_wide'] = 1
    if width >= 4096:
        levels['long_axis'] = 1
        actual = observed['index']
        if actual.get('max',0)-actual.get('min',0) >= width//2:
            levels['long_axis'] = 2
    return levels


def alignment_mode(inputs, size_lengths):
    size = inputs.get('size')
    theta = inputs.get('theta')
    mode = inputs.get('alignCorners')
    if not isinstance(size, list) or len(size) not in size_lengths:
        return None
    dims = [item.get('range_values') for item in size]
    if not all(type(n) is int and n > 0 for n in dims) or max(dims[2:]) <= 1:
        return None
    spatial = len(dims) - 2
    if not isinstance(theta, dict) or theta.get('shape') != [dims[0], spatial, spatial + 1]:
        return None
    if isinstance(mode, dict) and mode.get('dtype') == 'bool':
        return mode.get('range_values')
    return None


# A one-sided floating-point range safely proves a sign above the smallest
# normal magnitude. Subnormal handling can vary across execution devices.
NORMAL_MIN = {'fp16': 2**-14, 'bf16': 2**-126, 'fp32': 2**-126, 'fp64': 2**-1022}
INTEGER_LIMITS = {'bool': (0, 1), 'uint8': (0, 255),
                  **{f'int{n}': (-(2**(n-1)), 2**(n-1)-1) for n in (8, 16, 32, 64)}}


def sign_level(entry, output, sign):
    dtype = entry['dtype']
    if dtype not in NORMAL_MIN and dtype not in INTEGER_LIMITS or not math.prod(entry['shape']):
        return 0
    data = facts(entry, output, entry['name'])
    if data.get('min') is not None and data.get('max') is not None:
        present = {'negative': data['min'] < 0, 'positive': data['max'] > 0, 'zero': data.get('zero')}
        return 2 if present[sign] else 0
    span = bounds(entry)
    if span is None:
        return 0
    lo, hi = span
    if dtype in INTEGER_LIMITS:
        low, high = INTEGER_LIMITS[dtype]
        if not (low <= lo <= hi <= high and int(lo) == lo and int(hi) == hi):
            return 0
    threshold = NORMAL_MIN.get(dtype, 1)
    if sign == 'negative':
        return 2 if hi <= -threshold else int(lo < 0)
    if sign == 'positive':
        return 2 if lo >= threshold else int(hi > 0)
    return 2 if lo == hi == 0 else int(lo <= 0 <= hi)


def named_inputs(row):
    inputs = {}
    for argument in row['inputs']:
        if isinstance(argument, dict):
            inputs[argument.get('name')] = argument
        elif isinstance(argument, list) and argument and all(isinstance(e, dict) for e in argument):
            name = argument[0].get('name')
            if all(e.get('name') == name for e in argument):
                inputs[name] = argument
    return inputs


def semantic_points(row, output, rules):
    return behavior_levels(named_inputs(row), output, rules)


def behavior_levels(inputs, output, rules):
    levels = {}
    for rule in rules:
        key = rule['id']
        levels[key] = 0
        if 'structural' in rule:
            levels[key] = 2 if classify(inputs, rule) == key else 0
            continue
        if 'shape_relation' in rule:
            operands = [inputs.get(name) for name in rule['inputs']]
            if not all(isinstance(entry, dict) for entry in operands):
                continue
            shapes = [entry.get('shape') for entry in operands]
            if not all(isinstance(s, list) and all(type(d) is int and d > 0 for d in s) for s in shapes):
                continue
            same = all(s == shapes[0] for s in shapes)
            rank = max(map(len, shapes))
            padded = [[1] * (rank - len(s)) + s for s in shapes]
            compatible = all(len(set(axis) - {1}) <= 1 for axis in zip(*padded))
            # Compatible shapes expand a dimension only if they still differ after padding.
            expands = compatible and any(shape != padded[0] for shape in padded[1:])
            covered = same if rule['shape_relation'] == 'same_shape' else expands
            levels[key] = 2 if covered else 0
            continue
        if 'attr_value' in rule:
            if alignment_mode(inputs, rule['size_lengths']) is rule['attr_value']:
                levels[key] = 2
            continue
        entry = inputs.get(rule['input_name'])
        if not isinstance(entry, dict):
            continue
        levels[key] = sign_level(entry, output, rule['sign'])
    return levels
