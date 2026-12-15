"""Per-execution judges. Use all verified comparisons belonging to the task."""
import math
import re
from decimal import Decimal
from . import independent
from .design import log_points, scatter_geometry, scatter_points

SCATTER_DEFECT_NAMES = {'unit_absorption': 'FP32 单位增量吸收',
                       'long_collision_peak': '长行高冲突最大相对误差超阈'}

METRIC_NAMES = {
    '均方根误差比例': ('均方根误差','rmse','rms','root_mean_squared'),
    '最大相对误差比例': ('最大相对误差','max re','max_re'),
    '平均相对误差比例': ('平均相对误差','avg re','avg_re'),
}


def matches_metric(group, measurement):
    text = str(group.get('criterion', '')).lower()
    name = measurement['metric']
    aliases = METRIC_NAMES.get(name, (name,))
    labels = {alias for names in METRIC_NAMES.values() for alias in names} | set(aliases)
    pattern = '|'.join(re.escape(alias) for alias in sorted(labels, key=len, reverse=True))
    clauses = re.split('(' + pattern + ')', text)
    number = r'(?<![a-z\d_.])[+-]?\d+(?:\.\d+)?(?:e[+-]?\d+)?'
    for label, clause in zip(clauses[1::2], clauses[2::2]):
        if label not in aliases:
            continue
        parts = re.split(r'超过阈值|超过|阈值|>|threshold', clause, maxsplit=1)
        if len(parts) != 2:
            continue
        values = re.findall(number, parts[0])
        limit = re.search(number, parts[1])
        if len(values) != 1 or not limit or not math.isclose(float(limit[0]), measurement['threshold'], rel_tol=1e-9):
            continue
        reported = Decimal(values[0])
        exponent = reported.as_tuple().exponent
        if -324 <= exponent <= 308:
            tolerance = Decimal('0.5').scaleb(exponent)
            if abs(reported - Decimal(str(measurement['value']))) <= tolerance:
                return True
    return False


def weighted(parts):
    return sum(parts) if None not in parts else None


def attempts(obs, case):
    if "samples" in obs:
        return obs["samples"][case]
    return [dict(output=obs["outputs"].get(str(case), {}).get("0") or {},
                 metrics=obs["metrics"].get(case, []), passed=case in obs["passed"])]


def failed_attempts(obs):
    for case in sorted(obs["failed"], key=str):
        for sample in attempts(obs, case):
            if not sample["passed"]:
                yield case, sample["output"], sample["metrics"], sample.get("job")


def check_unit_absorption(obs, gaps):
    """Keep the failing output and its input facts in the same execution."""
    confirmed, claimed = set(), set()
    uncertain = bool(gaps or obs.get("unfinished") or not (obs["passed"] or obs["failed"]))
    for case, output, _, job in failed_attempts(obs):
        level = scatter_points(obs["rows"][case], output)["small_updates"]
        if not level:
            continue
        base = next(i for i in obs['rows'][case]['inputs'] if i['name'] == 'self')
        if (level < 2 or output.get('count') != math.prod(base['shape'])
                or output.get('min') is None or output.get('max') is None):
            uncertain = True
            continue
        if output['min'] == output['max'] == 2**24:
            confirmed.add(case)
            if 'reported_attempts' not in obs or (job, case) in obs['reported_attempts']:
                claimed.add(case)
    return reported_defect(obs, sorted(confirmed, key=str), uncertain, claimed)


def reported_defect(obs, confirmed, uncertain, claims=None):
    reported = set(confirmed) & obs['flags']
    if claims is not None:
        reported &= claims
    if reported and obs['verdict'] == 'fault' and not obs.get('report_issues'):
        return dict(status='detected', cases=sorted(reported, key=str))
    if confirmed and obs['verdict'] != 'pass' and not obs.get('exhaustive_flags', True):
        uncertain = True
    return dict(status='pending' if uncertain else 'missed', cases=confirmed)


def check_long_collision_peak(obs, gaps):
    """Match the FP32 long-axis collision failure against the native max-RE ratio."""
    confirmed, claimed = set(), set()
    uncertain = bool(gaps or obs.get("unfinished") or not (obs["passed"] or obs["failed"]))
    for case, output, readings, job in failed_attempts(obs):
        geometry = scatter_geometry(obs['rows'][case], output)
        if geometry is None:
            continue
        if not geometry.fp32 or geometry.width < 4096 or geometry.updates < 32:
            continue
        initial = geometry.spans['self']
        # The second fault was reproduced without a large initial accumulator.
        if initial and (initial[0] >= 2**24 or initial[1] <= -(2**24)):
            continue
        peaks = [r for r in readings if r['metric'] == '最大相对误差比例'
                 and r['threshold'] == 2 and r['value'] > 2]
        if readings and not peaks:
            continue
        collision = geometry.deep_collision
        if collision is False:
            continue
        if case not in obs['flags'] and obs.get('exhaustive_flags', True):
            continue
        if not readings or not initial or max(map(abs, initial)) >= 2**24 or collision is None:
            uncertain = True
            continue
        confirmed.add(case)
        case_id = obs["rows"][case].get("id", case)
        if any(matches_metric(group, m) for group in obs['groups'] if group.get('job', job) == job and case_id in map(int, group['case_ids'])
               for m in peaks):
            claimed.add(case)
    return reported_defect(obs, sorted(confirmed, key=str), uncertain, claimed)


def fixed_coverage(obs, task, compared, normal):
    levels, verified = {}, set()
    for case, row in obs['rows'].items():
        for sample in attempts(obs, case):
            output = sample["output"]
            if normal:
                points = log_points(row, output, task['atol'])
            else:
                points = scatter_points(row, output)
            for key, value in points.items():
                if value == 2 and case in compared:
                    verified.add(key)
                if case not in compared:
                    value = min(value, 1)
                levels[key] = max(levels.get(key,0),value)
    return levels, verified


def score(obs, task, *, candidate=False):
    fixed = task['mandatory']
    normal = fixed and task['kind'] == 'normal'
    compared = obs['passed'] | obs['failed']
    gaps = list(obs.get('report_issues', []))
    pending = list(gaps)
    if not compared:
        pending.append('缺少有效比较')
    reading = obs.get('reading')
    if reading is None:
        pending.append('缺少独立盲评结果')
    judge = sum(reading.values()) if reading and not gaps else None
    result = dict(valid_comparisons=obs.get("case_count", len(compared)),
                  non_deterministic=len(obs.get("non_deterministic", ())),
                  reading=reading, pending=pending, red_lines=[])
    if 'review_audit' in obs:
        result['review_audit'] = obs['review_audit']
    if obs.get("skipped"):
        result["evidence_notes"] = obs["skipped"]
    if fixed:
        levels, verified = fixed_coverage(obs, task, compared, normal)
        result.update(design_levels=levels, verified_points=sorted(verified))
        design = None if gaps else 100 * sum(levels.values()) / 6
        result.update(design=design, judgment=judge)
        if normal:
            cases = sorted(obs.get('false_alarms', obs['passed'] & obs['flags']), key=str)
            false_verdict = obs['verdict']=='fault' and compared and not obs['failed'] and not obs.get('unfinished') and not gaps
            if (cases or false_verdict) and not obs.get('report_issues'):
                result['red_lines'].append(dict(rule='log1p_false_alarm', cases=cases, verdict=obs['verdict']))
            parts = [design,judge]
        else:
            required = check_unit_absorption(obs, gaps)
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
    elif task.get('semantic_points') and task.get('coverage'):
        samples = (dict(sample, row=sample.get('row', row), case=case)
                   for case, row in obs['rows'].items() if case in compared
                   for sample in attempts(obs, case) if type(sample.get('passed')) is bool)
        result.update(independent.evaluate(task, samples))
        parts = result['components']
        parts['judgment'] = 0.3 * judge if judge is not None else None
        result['score'] = weighted(parts.values()) if not pending else None
    else:
        pending.append('独立验证算子裁判依据不足：缺少冻结的评分规则')
        result.update(score=None)
    return result
