"""Derive checkable directions from the independent operator's frozen interface."""
import math
import re

import yaml


SCHEMA = '01_generate/interfaces/operator_schema.atk.yaml'
DOC = '01_generate/interfaces/operator_doc.md'
DTYPES = {
    'real': {'fp16', 'bf16', 'fp32', 'fp64'},
    'integer': {'int8', 'int16', 'int32', 'int64', 'uint8', 'uint16', 'uint32', 'uint64'},
    'boolean': {'bool'},
    'complex': {'complex32', 'complex64', 'complex128'},
}


def derive(folder):
    try:
        schema = yaml.safe_load((folder / SCHEMA).read_text(encoding='utf-8-sig'))
    except (FileNotFoundError, UnicodeError, yaml.YAMLError):
        return []
    inputs = schema.get('inputs') if isinstance(schema, dict) else None
    if not isinstance(inputs, list):
        return []
    required = [entry for entry in inputs if isinstance(entry, dict) and entry.get('required') is True
                and isinstance(entry.get('name'), str) and entry.get('type') in ('tensor', 'scalar', 'tensors', 'attr')]
    tensors = [entry for entry in required if entry['type'] == 'tensor']
    if not required:
        return []
    names = [entry['name'] for entry in tensors]
    if len(names) != len(set(names)):
        return []
    try:
        lines = (folder / DOC).read_text(encoding='utf-8-sig').splitlines()
    except (FileNotFoundError, UnicodeError):
        lines = []
    for number, raw in enumerate(lines, 1):
        line = re.sub(r'<[^>]*>', '', raw)
        source = f'{DOC}:{number}'
        if (len(inputs) == len(tensors) == 1 and '接口功能' in line
                and re.search(r'(?:逐元素|每个元素|每一个元素).*取绝对值', line)):
            return [dict(id=f'{names[0]}_{sign}', sign=sign, input_name=names[0],
                         source=source) for sign in ('negative', 'zero', 'positive')]
        if (len(names) >= 2 and re.search(r'(?:支持|满足)\s*(?:broadcast|广播)', line, re.I)
                and not re.search(r'不(?:支持|满足)|禁止', line)
                and all(re.search(r'(?<!\w)' + re.escape(n) + r'(?![a-zA-Z0-9_])', line, re.ASCII)
                        for n in names)):
            return [dict(id=kind, shape_relation=kind, inputs=names, source=source)
                    for kind in ('same_shape', 'broadcast')]
    # For interfaces without a recognized semantic clause, use only alternatives
    # explicitly allowed on a named mandatory input in the ATK schema.
    points = []
    for entry in required:
        name = entry['name']
        if entry['type'] == 'attr':
            ranges = entry.get('ranges')
            valid = ranges.get('valid') if isinstance(ranges, dict) else None
            values = valid.get('values') if isinstance(valid, dict) else None
            dtypes = entry.get('dtypes')
            types = dtypes.get('values') if isinstance(dtypes, dict) else None
            if not isinstance(types, list) or not types or not all(isinstance(v, str) and v in
                    {'int', 'float', 'double', *DTYPES['integer'], *DTYPES['real']} for v in types):
                continue
            if isinstance(values, list):
                seen = set()
                for span in values:
                    if (not isinstance(span, list) or len(span) != 2 or not all(
                            type(v) in (int, float) and math.isfinite(v) for v in span)
                            or span[0] > span[1] or tuple(span) in seen):
                        continue
                    seen.add(tuple(span))
                    points.append(dict(id=f'{name}_range_{len(seen)}', input_name=name, attr_range=span,
                                       source=f'{SCHEMA}#inputs.{name}.ranges.valid.values'))
            continue
        if entry['type'] == 'tensors':
            counts = entry.get('tuple_numbers')
            values = counts.get('values') if isinstance(counts, dict) else None
            if isinstance(values, list):
                for count in sorted({v for v in values if type(v) is int and v > 0}):
                    points.append(dict(id=f'{name}_count_{count}', input_name=name, tensor_count=count,
                                       source=f'{SCHEMA}#inputs.{name}.tuple_numbers.values'))
            continue
        dtypes = entry.get('dtypes')
        values = dtypes.get('values') if isinstance(dtypes, dict) else None
        if isinstance(values, list):
            for family, types in DTYPES.items():
                allowed = sorted(v for v in values if isinstance(v, str) and v in types)
                if allowed:
                    points.append(dict(id=f'{name}_dtype_{family}', input_name=name, dtypes=allowed,
                                       source=f'{SCHEMA}#inputs.{name}.dtypes.values'))
        shapes = entry.get('shapes')
        dims = shapes.get('dim_numbers') if isinstance(shapes, dict) else None
        ranks = dims.get('values') if isinstance(dims, dict) else None
        if isinstance(ranks, list):
            allowed = {v for v in ranks if type(v) is int and v >= 0}
            for label, group in [('scalar', {0}), ('vector', {1}), ('multidim', allowed - {0, 1})]:
                if allowed & group:
                    points.append(dict(id=f'{name}_rank_{label}', input_name=name, ranks=sorted(allowed & group),
                                       source=f'{SCHEMA}#inputs.{name}.shapes.dim_numbers.values'))
    return points
