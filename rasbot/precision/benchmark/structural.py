"""Bind and evaluate independent design points defined by shapes and attributes."""


MODES = {
    'scan': ('last_axis', 'nonlast_axis'),
    'concatenate': ('equal_extents', 'unequal_extents'),
    'reduce': ('remove_dimensions', 'keep_dimensions'),
    'pool3d': ('even_bins', 'uneven_bins'),
}
TYPES = {
    'scan': ('tensor', 'attr'), 'concatenate': ('tensors', 'attr'),
    'reduce': ('tensor', 'attrs', 'attr'), 'pool3d': ('tensor', 'attrs'),
}


def values(entry, *keys):
    for key in (*keys, 'values'):
        entry = entry.get(key) if isinstance(entry, dict) else None
    return entry if isinstance(entry, list) else []


def integer_ranges(entry):
    spans = []
    for value in values(entry, 'ranges', 'valid'):
        if type(value) is int:
            spans.append([value, value])
        elif (isinstance(value, list) and len(value) == 2 and all(type(v) is int for v in value)
              and value[0] <= value[1]):
            spans.append(value)
    return spans


def allowed(value, spans):
    return type(value) is int and any(lo <= value <= hi for lo, hi in spans)


def allowed_axes(ranks, spans):
    return {(r, d % r) for r in ranks for d in range(-r, r) if allowed(d, spans)}


def bind(behavior, names, bound, source):
    modes = MODES[behavior]
    tensor, attr = (bound[n] for n in names[:2])
    ranks = [r for r in values(tensor, 'shapes', 'dim_numbers') if type(r) is int and 1 <= r <= 8]
    spans = integer_ranges(attr)
    if not spans or not any(t in ('int', 'int64_t', 'int64', 'int32') for t in values(attr, 'dtypes')):
        return []
    rule = dict(structural=behavior, inputs=list(names), ranks=ranks, spans=spans, source=source)
    if behavior == 'pool3d':
        rule['ranks'] = [r for r in ranks if r in (4, 5)]
        if 3 not in values(attr, 'tuple_numbers') or not any(hi >= 1 for _, hi in spans):
            return []
        if not any(hi >= 2 for _, hi in spans):
            modes = ('even_bins',)
    else:
        axes = allowed_axes(ranks, spans)
        if not axes:
            return []
        if behavior == 'scan':
            modes = [mode for mode in modes if any((d == r-1) == (mode == 'last_axis') for r, d in axes)]
        if behavior == 'reduce':
            keep = bound[names[2]]
            if 'bool' not in values(keep, 'dtypes'):
                return []
            flags = [v for v in values(keep, 'ranges', 'valid') if type(v) is bool]
            modes = [mode for mode in modes if (mode == 'keep_dimensions') in flags]
        if behavior == 'concatenate':
            counts = [n for n in values(tensor,'tuple_numbers') if type(n) is int and n >= 2]
            if not counts:
                return []
            rule['counts'] = counts
    if not rule['ranks']:
        return []
    return [dict(rule, id=mode) for mode in modes]


def classify(inputs, rule):
    names = rule['inputs']
    tensor, attr = (inputs.get(n) for n in names[:2])
    kind = rule['structural']
    tensors = tensor if kind == 'concatenate' else [tensor]
    if not isinstance(tensors, list) or (kind == 'concatenate' and len(tensors) not in rule['counts']):
        return None
    shapes = [t.get('shape') if isinstance(t, dict) else None for t in tensors]
    if not all(isinstance(s, list) and len(s) in rule['ranks'] and all(type(n) is int and n > 0 for n in s)
               for s in shapes):
        return None
    shape = shapes[0]
    rank = len(shape)
    attrs = attr if kind in ('pool3d', 'reduce') else [attr]
    if (not isinstance(attrs, list) or not attrs or
            not all(isinstance(a, dict) and a.get('dtype') in ('int','int64_t','int64','int32') for a in attrs)):
        return None
    numbers = [a.get('range_values') for a in attrs]
    if not all(allowed(n, rule['spans']) for n in numbers):
        return None
    if kind == 'pool3d':
        spatial = shape[-3:]
        if len(numbers) != 3 or not all(0 < n <= size for n, size in zip(numbers, spatial)) or numbers == spatial:
            return None
        return 'uneven_bins' if any(size % n for size, n in zip(spatial, numbers)) else 'even_bins'
    if not all(-rank <= n < rank for n in numbers):
        return None
    axes = [n % rank for n in numbers]
    axis = axes[0]
    if kind == 'scan':
        if shape[axis] <= 1:
            return None
        return 'last_axis' if axis == rank-1 else 'nonlast_axis'
    if kind == 'reduce':
        keep = inputs.get(names[2])
        if len(set(axes)) != len(axes) or all(shape[i] == 1 for i in axes):
            return None
        if isinstance(keep, dict) and keep.get('dtype') == 'bool' and type(keep.get('range_values')) is bool:
            return 'keep_dimensions' if keep['range_values'] else 'remove_dimensions'
        return None
    if any(len(s) != rank or s[:axis]+s[axis+1:] != shape[:axis]+shape[axis+1:] for s in shapes):
        return None
    return 'equal_extents' if all(s[axis] == shape[axis] for s in shapes) else 'unequal_extents'
