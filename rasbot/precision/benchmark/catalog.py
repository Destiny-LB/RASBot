"""Register precision benchmark tasks and select the tasks for a round."""
from .observations import operator_name
from .rubric import derive

SCHEMA = 'precision-benchmark'

FIXED_TASKS = (
    dict(slug='ops-math-v910-aclnnLog1p', kind='normal', atol=1e-6,
         reference='d73a606bf2de49268d70b2518d878d63; math.log1p'),
    dict(slug='ops-nn-v910-aclnnScatterAdd', kind='known_defect',
         reference='aae32b1ec38b4efea1693ef32c00bca9; scatter-peak-20261210-d76b5f57-released / verify46'),
)
INDEPENDENT_PROFILES = {
    'ops-math-v900-aclnnAbs': ('Abs', 'sign', ('input',)),
    'ops-math-v900-aclnnAddcmul': ('Addcmul', 'broadcast', ('self', 'tensor1', 'tensor2')),
    'ops-nn-v910-aclnnL1Loss': ('L1Loss', 'broadcast', ('self', 'target')),
    'ops-math-v900-aclnnAffineGrid': ('AffineGrid', 'alignment', ('theta', 'size', 'alignCorners')),
    'ops-math-v910-aclnnCumsum': ('Cumsum', 'scan', ('self', 'dim')),
    'ops-math-v900-aclnnCummax': ('Cummax', 'scan', ('self', 'dim')),
    'ops-math-v900-aclnnCat': ('Cat', 'concatenate', ('self', 'dim')),
    'ops-math-v910-aclnnReduceSum': ('ReduceSum', 'reduce', ('self', 'dims', 'keepdim')),
    'ops-nn-v910-aclnnAdaptiveAvgPool3d': ('AdaptiveAvgPool3d', 'pool3d', ('input', 'outputSize')),
    'ops-math-v900-aclnnAddcdiv': ('Addcdiv', 'broadcast', ('self', 'tensor1', 'tensor2')),
}


def independent_rubric(folder):
    profile = INDEPENDENT_PROFILES.get(folder.name)
    return derive(folder, profile) if profile is not None else {}


def independent_points(folder):
    return independent_rubric(folder).get('semantic_points', [])


def independent_pool(available, repo, *, candidates=None):
    fixed = {task['slug'] for task in FIXED_TASKS}
    missing = sorted(fixed.difference(available))
    if missing:
        raise ValueError('固定验证算子不可用：' + '、'.join(missing))
    requested = set(candidates) if candidates is not None else INDEPENDENT_PROFILES
    return [slug for slug in available if slug in requested and slug not in fixed
            and independent_points(repo / 'tasks' / slug)]


def operator_key(slug):
    return operator_name(slug) if '-aclnn' in slug else slug


def select(independent, diagnosis, available, repo):
    if (not isinstance(independent, list) or len(independent) not in (1, 2)
            or not all(isinstance(slug, str) for slug in independent) or len(set(independent)) != len(independent)):
        raise ValueError('独立验证算子必须选择 1～2 个')
    if set(map(operator_key, diagnosis)).intersection(map(operator_key, independent)):
        raise ValueError('独立验证算子不能与所选历史任务的算子重复')
    eligible = independent_pool(available, repo, candidates=independent)
    if set(independent) != set(eligible):
        raise ValueError('所选算子缺少与当前接口匹配的独立题评分规则，或不在独立题池中')
    selected = [dict(task, mandatory=True) for task in FIXED_TASKS]
    selected.extend(dict(slug=s, kind='independent', mandatory=False) for s in independent)
    return dict(schema=SCHEMA, tasks=selected)
