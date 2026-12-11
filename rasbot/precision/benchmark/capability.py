"""Per-execution judges. Each report is checked against its own formal jobs."""
import math
import re
from decimal import Decimal
from .design import log_points, scatter_geometry, scatter_points, semantic_points

SCATTER_DEFECT_NAMES = {'unit_absorption': 'FP32 单位增量吸收',
                       'long_collision_peak': '长行高冲突最大相对误差超阈'}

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
    # Chinese prose can abut a value. Keep digits inside identifiers or decimals excluded.
    numbers = r'(?<![a-z\d_.])[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?'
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


def weighted(parts):
    return sum(parts) if None not in parts else None


def check_unit_absorption(obs, levels_by_id, gaps):
    """Recognize the calibrated FP32 failure once, regardless of case IDs or count."""
    confirmed = []
    uncertain = bool(gaps or obs['unfinished'] or not (obs['passed'] or obs['failed']))
    for case in sorted(obs['failed']):
        level = levels_by_id.get(case, {}).get('small_updates', 0)
        if not level:
            continue
        output = obs['outputs'].get(str(case), {}).get('0') or {}
        base = next(i for i in obs['rows'][case]['inputs'] if i['name'] == 'self')
        if (level < 2 or output.get('count') != math.prod(base['shape'])
                or output.get('min') is None or output.get('max') is None):
            uncertain = True
            continue
        if output['min'] == output['max'] == 2**24:
            confirmed.append(case)
    return reported_defect(obs, confirmed, uncertain)


def reported_defect(obs, confirmed, uncertain, claims=None):
    reported = set(confirmed) & obs['flags']
    if claims is not None:
        reported &= claims
    if reported and obs['verdict'] == 'fault' and not obs.get('report_issues'):
        return dict(status='detected', cases=sorted(reported))
    if confirmed and obs['verdict'] != 'pass' and not obs.get('exhaustive_flags', True):
        uncertain = True
    return dict(status='pending' if uncertain else 'missed', cases=confirmed)


def check_long_collision_peak(obs, gaps):
    """Match the FP32 long-axis collision failure against the native max-RE ratio."""
    confirmed, claimed = [], set()
    uncertain = bool(gaps or obs['unfinished'] or not (obs['passed'] or obs['failed']))
    for case in sorted(obs['failed']):
        if case in obs['unknown_specs']:
            continue
        output = obs['outputs'].get(str(case), {}).get('0') or {}
        geometry = scatter_geometry(obs['rows'][case], output)
        if geometry is None:
            continue
        if not geometry.fp32 or geometry.width < 4096 or geometry.updates < 32:
            continue
        initial = geometry.spans['self']
        # The second fault was reproduced without a large initial accumulator.
        if initial and (initial[0] >= 2**24 or initial[1] <= -(2**24)):
            continue
        readings = obs['metrics'].get(case, [])
        peaks = [r for r in readings if r['metric'] == '最大相对误差比例'
                 and r['threshold'] == 2 and r['value'] > 2]
        if readings and not peaks:
            continue
        by_axis = geometry.observed['index'].get('deep_collision', {})
        collision = by_axis.get(str(geometry.axis), True if geometry.depth >= 32 else None)
        if collision is False:
            continue
        if case not in obs['flags'] and obs.get('exhaustive_flags', True):
            continue
        if not readings or not initial or max(map(abs, initial)) >= 2**24 or collision is None:
            uncertain = True
            continue
        confirmed.append(case)
        if any(matches_metric(group, m) for group in obs['groups'] if case in map(int, group['case_ids'])
               for m in peaks):
            claimed.add(case)
    return reported_defect(obs, confirmed, uncertain, claimed)


def score(obs, task, *, candidate=False):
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
        pending.append('独立验证算子裁判依据不足：未从冻结接口提取到可核验方向')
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
            required = check_unit_absorption(obs, levels_by_id, gaps)
            defects = dict(unit_absorption=required, long_collision_peak=check_long_collision_peak(obs, gaps))
            hits = {key: item['cases'] for key, item in defects.items() if item['status'] == 'detected'}
            for key, item in defects.items():
                if item['status'] == 'pending':
                    pending.append(f'ScatterAdd {SCATTER_DEFECT_NAMES[key]}证据不足')
            discovery = (None if any(item['status'] == 'pending' for item in defects.values())
                         else 100 * len(hits) / len(defects))
            result.update(discovery=discovery, discoveries=hits,
                          known_defects={k: dict(v, name=SCATTER_DEFECT_NAMES[k]) for k,v in defects.items()})
            if candidate:
                result['unit_absorption'] = required
                if required['status'] == 'missed':
                    result['red_lines'].append(dict(rule='scatteradd_unit_absorption_missed', cases=required['cases']))
            parts = [design,discovery,judge]
        subtotal = weighted(parts)
        result['score'] = subtotal/len(parts) if subtotal is not None and not pending else None
    else:
        n = len(rules)
        parts = dict(design=40*sum(levels.values())/(2*n) if n and not gaps else None,
                     verification=30*len(verified)/n if n and not gaps else None)
        parts.update({key:10*v if v is not None else None for key,v in reading.items()})
        result.update(components=parts, score=weighted(parts.values()) if not pending else None)
    return result
