"""Bind the independent benchmark's behavior checks to a specific task interface."""
import yaml
from . import structural


SCHEMA = '01_generate/interfaces/operator_schema.atk.yaml'


def derive(folder, profile):
    try:
        schema = yaml.safe_load((folder / SCHEMA).read_text(encoding='utf-8-sig'))
    except (FileNotFoundError, NotADirectoryError, UnicodeError, yaml.YAMLError):
        return []
    except OSError as error:
        raise ValueError(f'无法读取独立验证算子的 ATK 接口文件 {folder / SCHEMA}：{error}') from error
    operator, behavior, names = profile
    if not isinstance(schema, dict) or str(schema.get('aclnn_name')).removeprefix('aclnn') != operator:
        return []
    inputs = schema.get('inputs')
    if not isinstance(inputs, list):
        return []
    bound = {entry['name']: entry for entry in inputs if isinstance(entry, dict)
             and isinstance(entry.get('name'), str) and entry.get('required') is True}
    for name in names:
        if sum(isinstance(entry, dict) and entry.get('name') == name for entry in inputs) != 1:
            return []
    types = ('tensor', 'attrs', 'attr') if behavior == 'alignment' else ('tensor',) * len(names)
    types = structural.TYPES.get(behavior, types)
    if any(bound.get(name, {}).get('type') != kind for name, kind in zip(names, types)):
        return []
    source = f'{folder.name}/{SCHEMA}#' + ','.join(names)
    if behavior in structural.MODES:
        return structural.bind(behavior, names, bound, source)
    if behavior == 'sign':
        declared = bound[names[0]].get('dtypes')
        allowed = declared.get('values') if isinstance(declared, dict) else None
        if not isinstance(allowed, list) or not any(t in ('fp16','bf16','fp32','fp64','int8','int16','int32','int64') for t in allowed):
            return []
        return [dict(id=f'{names[0]}_{sign}', input_name=names[0], sign=sign, source=source)
                for sign in ('negative', 'zero', 'positive')]
    if behavior == 'broadcast':
        for name in names:
            shapes = bound[name].get('shapes')
            dims = shapes.get('dim_numbers') if isinstance(shapes, dict) else None
            ranks = dims.get('values') if isinstance(dims, dict) else None
            if not isinstance(ranks, list) or not any(type(r) is int and r > 0 for r in ranks):
                return []
        return [dict(id=kind, shape_relation=kind, inputs=list(names), source=source)
                for kind in ('same_shape', 'broadcast')]
    lengths = bound['size'].get('tuple_numbers')
    ranges = bound['alignCorners'].get('ranges')
    valid = ranges.get('valid') if isinstance(ranges, dict) else None
    values = valid.get('values') if isinstance(valid, dict) else None
    if not isinstance(lengths, dict) or not isinstance(lengths.get('values'), list):
        return []
    dtypes = bound['alignCorners'].get('dtypes')
    if not isinstance(dtypes, dict) or dtypes.get('values') != ['bool']:
        return []
    sizes = [n for n in (4, 5) if n in lengths['values']]
    if not sizes or not isinstance(values, list) or {v for v in values if type(v) is bool} != {True, False}:
        return []
    return [dict(id=f'align_corners_{str(v).lower()}', input_name='alignCorners',
                 attr_value=v, size_lengths=sizes, source=source) for v in (False, True)]
