"""Evidence levels per design point: absent, plausible input, verified comparison."""
import math
import struct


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
            if hi >= lower and lo <= upper and (key != 'near_zero' or lo != 0 or hi != 0):
                scores[key] = 1
                # Require endpoints representable in the declared dtype. A range
                # crossing zero cannot prove a nonzero sample was materialized.
                if lower < lo <= hi <= upper and (key != 'near_zero' or lo*hi > 0):
                    fmt = {'fp16':'e','fp32':'f','fp64':'d','bf16':'f'}[dtype]
                    raw = [struct.pack('>'+fmt, v) for v in span]
                    if all(struct.unpack('>'+fmt, b)[0] == v and (dtype != 'bf16' or b[-2:]==bytes(2))
                           for v,b in zip(span,raw)):
                        scores[key] = 2
    if n*width > 32 and n*width % 32:
        scores['tail'] = 1
        if output.get('tail_signal', 0) > tolerance:
            scores['tail'] = 2
        elif span and -1 < span[0] <= span[1] and span[0]*span[1] > 0:
            if min(abs(math.log1p(x)) for x in span) > tolerance:
                scores['tail'] = 2
    return scores


def scatter_points(row, output):
    inputs = {i['name']:i for i in row['inputs']}
    base, index, src = (inputs[k] for k in ('self','index','src'))
    levels = dict(small_updates=0, deep_wide=0, long_axis=0)
    axis = inputs['dim']['range_values']
    if isinstance(axis,list) and len(axis)==2 and axis[0]==axis[1]:
        axis = axis[0]
    shape = base['shape']
    if type(axis) is not int or not -len(shape) <= axis < len(shape) or not math.prod(index['shape']):
        return levels
    axis %= len(shape)
    width, updates = shape[axis], index['shape'][axis]
    observed = {k:facts(inputs[k],output,k) for k in ('self','index','src')}
    spans = {k:([v['min'],v['max']] if 'min' in v else bounds(inputs[k])) for k,v in observed.items()}
    idx, values, initial = (spans[k] for k in ('index','src','self'))
    buckets = idx[1]-idx[0]+1 if idx else width
    depth = math.ceil(updates/max(1,buckets))
    if base['dtype'] == src['dtype'] == 'fp32' and initial and values and updates >= 2:
        if initial[1] >= 2**24 and values[0] <= 1 <= values[1]:
            levels['small_updates'] = 1
            if initial == [2**24,2**24] and values == [1,1] and depth >= 2:
                levels['small_updates'] = 2
    actual = observed['src']
    if depth >= 32 and actual.get('max', 0) - actual.get('min', 0) >= 100:
        levels['deep_wide'] = 2
    elif updates >= 32 and values and max(map(abs, values)) >= 100:
        levels['deep_wide'] = 1
    if width >= 4096:
        levels['long_axis'] = 1
        actual = observed['index']
        if actual.get('max',0)-actual.get('min',0) >= width//2:
            levels['long_axis'] = 2
    return levels


def semantic_points(row, output, rules):
    levels = {}
    inputs = {}
    for argument in row['inputs']:
        if isinstance(argument, dict):
            inputs[argument.get('name')] = argument
        elif isinstance(argument, list) and argument and all(isinstance(e, dict) for e in argument):
            name = argument[0].get('name')
            if all(e.get('name') == name for e in argument):
                inputs[name] = argument
    for rule in rules:
        key = rule['id']
        levels[key] = 0
        if 'shape_relation' in rule:
            operands = [inputs.get(name) for name in rule['inputs']]
            if not all(isinstance(entry, dict) for entry in operands):
                continue
            shapes = [entry.get('shape') for entry in operands]
            if not all(isinstance(s, list) and all(type(d) is int and d >= 0 for d in s) for s in shapes):
                continue
            same = all(s == shapes[0] for s in shapes)
            rank = max(map(len, shapes))
            padded = [[1] * (rank - len(s)) + s for s in shapes]
            compatible = all(len(set(axis) - {1}) <= 1 for axis in zip(*padded))
            covered = same if rule['shape_relation'] == 'same_shape' else compatible and not same
            levels[key] = 2 if covered else 0
            continue
        entry = inputs.get(rule['input_name'])
        if 'tensor_count' in rule:
            levels[key] = 2 if isinstance(entry, list) and len(entry) == rule['tensor_count'] else 0
            continue
        if not isinstance(entry, dict):
            continue
        if 'attr_range' in rule:
            value = entry.get('range_values')
            lo, hi = rule['attr_range']
            if type(value) in (float, int) and lo <= value <= hi:
                levels[key] = 2
            continue
        if 'dtypes' in rule:
            levels[key] = 2 if entry.get('dtype') in rule['dtypes'] else 0
            continue
        if 'ranks' in rule:
            shape = entry.get('shape')
            levels[key] = 2 if isinstance(shape, list) and len(shape) in rule['ranks'] else 0
            continue
        span = bounds(entry)
        data = facts(entry, output, 'input')
        if data.get('min') is not None:
            span = (data['min'], data['max'])
        sign = rule['sign']
        level = 0
        if span and math.prod(entry['shape']):
            lo, hi = span
            if sign == 'negative' and lo < 0:
                level = 2 if hi < 0 or data else 1
            elif sign == 'positive' and hi > 0:
                level = 2 if lo > 0 or data else 1
            elif sign == 'zero' and lo <= 0 <= hi:
                level = 2 if lo == hi or data.get('zero') else 0 if data else 1
        levels[rule['id']] = level
    return levels
