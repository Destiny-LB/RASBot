"""Per-execution judges. Use all verified comparisons belonging to the task."""
from . import independent, scatter_defects
from .design import log_points, scatter_points


def weighted(parts):
    return sum(parts) if None not in parts else None


def attempts(obs, case):
    if "samples" in obs:
        return obs["samples"][case]
    return [dict(output=obs["outputs"].get(str(case), {}).get("0") or {},
                 metrics=obs["metrics"].get(case, []), passed=case in obs["passed"])]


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
        pending.append(obs.get('review_error') or '缺少独立盲评结果')
    judge = sum(reading.values()) if reading and not gaps else None
    result = dict(non_deterministic=len(obs.get("non_deterministic", ())),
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
            elif candidate and any(a.get('job') == job and a['passed']
                                   for job, case in obs.get('uncertain_attempts', ())
                                   for a in attempts(obs, case)):
                pending.append('Log1p 误报红线缺少可核实的用例引用')
            parts = [design,judge]
        else:
            failures = ((case, sample.get('row', obs['rows'][case]), sample)
                        for case in sorted(obs['failed'], key=str)
                        for sample in attempts(obs, case) if sample['passed'] is False)
            result.update(scatter_defects.evaluate(failures, obs, candidate, pending))
            parts = [design, result['discovery'], judge]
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
