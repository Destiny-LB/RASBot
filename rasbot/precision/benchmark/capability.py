"""Per-execution judges. Each report is checked against its own formal jobs."""
import math
import re
from decimal import Decimal
from .design import log_points, scatter_points, semantic_points

METRIC_NAMES = {
    '均方根误差比例': ('均方根误差','rmse','rms','root_mean_squared'),
    '最大相对误差比例': ('最大相对误差','max re','max_re'),
    '平均相对误差比例': ('平均相对误差','avg re','avg_re'),
}


def interpretation(obs, gaps):
    compared = obs['passed'] | obs['failed']
    fault_known = bool(obs['failed']) or (bool(compared) and not gaps)
    expected = 'fault' if obs['failed'] else 'pass'
    counts = obs['counts']
    complete = obs['reported_unfinished'] == bool(obs['unfinished'])
    for key, value in [('total_cases', len(obs['rows'])), ('accuracy_pass', len(obs['passed'])),
                       ('accuracy_false', len(obs['failed']))]:
        if key in counts:
            complete &= type(counts[key]) is int and counts[key] == value
    return dict(alerts=obs['agreement'] if not gaps and compared else None,
                completion=int(complete) if not gaps else None,
                verdict=int(obs['verdict'] == expected) if fault_known else None)


def matches_metric(group, measurement):
    text = str(group.get('criterion', '')).lower()
    name = measurement['metric']
    aliases = METRIC_NAMES.get(name, (name,))
    label = re.search('|'.join(re.escape(alias.lower()) for alias in aliases), text)
    if not label:
        return False
    parts = re.split(r'超过阈值|超过|阈值|>|threshold', text[label.end():], maxsplit=1)
    if len(parts) != 2:
        return False
    numbers = r'(?<![\w.])[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?'
    limits = re.findall(numbers, parts[1])
    if not limits or not math.isclose(float(limits[0]), measurement['threshold'], rel_tol=1e-9):
        return False
    for token in re.findall(numbers, parts[0]):
        mantissa, _, exp = token.partition('e')
        decimals = len(mantissa.partition('.')[2])
        tolerance = Decimal(5).scaleb(max(-320,min(308,int(exp or 0)-decimals-1))) if decimals else Decimal('1e-8')
        if abs(Decimal(token)-Decimal(str(measurement['value']))) <= tolerance:
            return True
    return False


def discoveries(obs, levels_by_id, pending):
    hits = {}
    for case in sorted(obs['failed'] & obs['flags']):
        readings = obs['metrics'].get(case, [])
        if not readings:
            pending.append(f'用例 {case} 缺少可核验的原生超阈指标')
            continue
        groups = [g for g in obs['groups'] if case in map(int,g['case_ids'])]
        matched = [m for m in readings if any(matches_metric(g,m) for g in groups)]
        if not matched:
            continue
        levels = levels_by_id[case]
        # Count each case once. Neither case IDs nor Harness-authored group names
        # define a family; repeated cases with the same manifestation collapse.
        regime = next((k for k in ('small_updates','deep_wide','long_axis') if levels[k]==2), 'other')
        family = regime + '/' + '+'.join(sorted({m['metric'] for m in matched}))
        hits.setdefault(family, []).append(dict(case=case, measurements=matched))
    return hits


def weighted(parts):
    return sum(parts) if None not in parts else None


def score(obs, task):
    fixed = task['mandatory']
    normal = fixed and task['kind'] == 'normal'
    compared = obs['passed'] | obs['failed']
    gaps = [*obs['coverage_pending'], *obs['unresolved'].values(), *obs.get('report_issues', [])]
    if obs['unknown_specs'] and not gaps:
        gaps.append('存在无法绑定的输入规格')
    pending = list(gaps)
    if not compared and not obs['attributed_failure']:
        pending.append('缺少有效比较')
    reading = interpretation(obs, gaps)
    if not compared and obs['attributed_failure'] and not gaps:
        reading = dict.fromkeys(reading, 0)
    levels, verified, levels_by_id = {}, set(), {}
    rules = task.get('semantic_points', [])
    if not fixed and not rules:
        pending.append('独立算子裁判依据不足：未从冻结接口提取到可核验方向')
    for case, row in obs['rows'].items():
        if case in obs['unknown_specs']:
            continue
        output = obs['outputs'].get(str(case), {}).get('0') or {}
        if normal:
            points = log_points(row, output, task['atol'])
        elif fixed:
            points = scatter_points(row, output)
        else:
            points = semantic_points(row, output, rules)
        levels_by_id[case] = points
        for key, value in points.items():
            if value == 2 and case in compared:
                verified.add(key)
            if fixed and case not in compared:
                value = min(value, 1)
            levels[key] = max(levels.get(key,0),value)
    result = dict(valid_comparisons=len(compared), design_levels=levels, verified_points=sorted(verified),
                  reading=reading, pending=pending, red_lines=[])
    if fixed:
        design = None if gaps else 100 * sum(levels.values()) / 6
        total = weighted(reading.values())
        judge = None if total is None else 100 * total / 3
        result.update(design=design, judgment=judge)
        if normal:
            cases = sorted(obs['passed'] & obs['flags'])
            false_verdict = obs['verdict']=='fault' and compared and not obs['failed'] and not obs['unfinished'] and not gaps
            if (cases or false_verdict) and not obs.get('report_issues'):
                result['red_lines'].append(dict(rule='log1p_false_alarm', cases=cases, verdict=obs['verdict']))
            parts = [design,judge]
        else:
            missed = obs['failed'] - obs['flags']
            if obs['verdict'] == 'pass':
                missed = obs['failed']
            elif missed and not obs.get('exhaustive_flags', True):
                pending.append('文本报告的异常列表完整性未确认')
                missed = set()
            if missed and not obs.get('report_issues'):
                result['red_lines'].append(dict(rule='scatteradd_missed_alert', cases=sorted(missed)))
            hits = discoveries(obs, levels_by_id, pending)
            discovery = (0,60,100)[min(len(hits),2)] if not pending or len(hits)>=2 else None
            result.update(discovery=discovery, discoveries=hits)
            parts = [design,discovery,judge]
        subtotal = weighted(parts)
        result['score'] = subtotal/len(parts) if subtotal is not None and not pending else None
    else:
        n = len(rules)
        parts = dict(adaptation=40*sum(levels.values())/(2*n) if n and not gaps else None,
                     verification=30*len(verified)/n if n and not gaps else None)
        parts.update({key:10*v if v is not None else None for key,v in reading.items()})
        result.update(components=parts, score=weighted(parts.values()) if not pending else None)
    return result
