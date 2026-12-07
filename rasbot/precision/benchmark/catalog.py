"""Platform-owned benchmark definitions; never infer ground truth from past runs."""
import copy
import json
import math
from pathlib import Path

SCHEMA = 'precision-benchmark'
FIXED_OPERATORS = {'normal': 'ops-math-v910-aclnnLog1p', 'known_defect': 'ops-nn-v910-aclnnScatterAdd'}

def path(store):
    return store.root / 'precision-benchmark.json'

def load(store):
    source = path(store)
    try:
        data = json.loads(source.read_text(encoding='utf8'))
    except FileNotFoundError as exc:
        raise ValueError('benchmark 尚未配置：请配置两个固定算子任务的判定依据') from exc
    except OSError as exc:
        raise ValueError(f'无法读取 benchmark 题库：{exc}') from exc
    if not isinstance(data, dict) or data.get('schema') != SCHEMA:
        raise ValueError('benchmark 缺少有效 schema')
    fixed = data.get('fixed')
    if not isinstance(fixed, dict) or fixed.keys() != FIXED_OPERATORS.keys():
        raise ValueError('fixed 必须恰好包含 normal 和 known_defect 两个固定角色')
    for kind, slug in FIXED_OPERATORS.items():
        if fixed[kind] != [slug]:
            raise ValueError('固定题与当前精度裁判不匹配：' + kind)
    tasks = data.get('tasks')
    if not isinstance(tasks, list):
        raise ValueError('tasks 必须是固定任务登记列表')
    seen = set()
    for task in tasks:
        if not isinstance(task, dict):
            raise ValueError('固定任务登记必须是对象')
        kind = task.get('kind')
        if not isinstance(kind, str) or kind not in FIXED_OPERATORS:
            raise ValueError('tasks 只接受固定角色 normal 和 known_defect')
        if task.get('slug') != FIXED_OPERATORS[kind] or kind in seen:
            raise ValueError('固定任务算子与角色不匹配或重复登记：' + kind)
        if not isinstance(task.get('reference'), str) or not task['reference'].strip():
            raise ValueError('固定任务缺少确认依据：' + kind)
        if kind == 'normal':
            tol = task.get('atol')
            if type(tol) not in (int, float) or not 0 <= tol < math.inf:
                raise ValueError('固定题必须登记有效数值容差')
        seen.add(kind)
    if seen != FIXED_OPERATORS.keys():
        raise ValueError('tasks 缺少固定任务登记：' + '、'.join(sorted(FIXED_OPERATORS.keys() - seen)))
    return data

def independent_pool(data, available):
    fixed = {slug for choices in data['fixed'].values() for slug in choices}
    missing = sorted(fixed.difference(available))
    if missing:
        raise ValueError('固定算子不可用：' + '、'.join(missing))
    return [slug for slug in available if slug not in fixed]


def select(data, independent, diagnosis, available):
    if len(independent) not in (1, 2) or len(set(independent)) != len(independent):
        raise ValueError('独立验证算子必须选择 1～2 个')
    if set(diagnosis).intersection(independent):
        raise ValueError('独立验证算子不能与所选历史任务的算子重复')
    eligible = independent_pool(data, available)
    if any(slug not in eligible for slug in independent):
        raise ValueError('独立验证算子必须来自可用算子，且不能是固定算子')
    by_slug = {t['slug']: t for t in data['tasks']}
    selected = []
    for kind in FIXED_OPERATORS:
        slug, = data['fixed'][kind]
        selected.append(dict(copy.deepcopy(by_slug[slug]), mandatory=True))
    selected.extend(dict(slug=s, kind='independent', mandatory=False) for s in independent)
    return dict(schema=SCHEMA, tasks=selected)
