"""Score both versions against the same frozen Precision benchmark."""
from statistics import geometric_mean

from ..promotion import canonical_gain
from .observations import HarnessExecutionFailure, measure, operator_name
from .capability import score
from .efficiency import (EFFICIENCY_DEADBAND, EFFICIENCY_HALF_GAIN, GAIN_SCALE,
                         credited_gain, task_duration, task_efficiency)


FIXED_WEIGHT = 0.6
TRANSFER_WEIGHT = 0.4
QUALITY_WEIGHT = 0.8
EFFICIENCY_WEIGHT = 0.2


def score_execution(trials, task, role):
    arm = dict(score=None, case_count=None, pending=[])
    matches = [t for t in trials if t['slug'] == task['slug'] and t['role'] == role]
    if len(matches) != 1:
        arm['pending'].append('缺少唯一、已核验的任务记录')
        return arm
    trial = matches[0]
    arm['task_id'] = trial.get('task_id')
    if 'verification_error' in trial:
        arm['issue_source'] = 'verification'
        arm['pending'].append(trial['verification_error'])
        return arm
    try:
        arm['shared_inputs_sha256'] = trial['shared_inputs_sha256']
        arm.update(task_duration(trial.get('provenance', {}).get('jobs', []), trial.get('task_timing'),
                                 trial.get('observed_job_ids', [])))
        observation = measure(operator_name(task['slug']), trial)
        arm['case_count'] = observation['case_count']
        if observation.get('review_error') and task.get('kind') != 'known_defect':
            arm['pending'].append(observation['review_error'])
            return arm
        arm.update(score(observation, task, candidate=role == 'candidate'))
    except HarnessExecutionFailure as exc:
        arm['case_count'] = 0
        if not task['mandatory'] and not task.get('semantic_points'):
            arm['pending'].append('独立验证算子裁判依据不足')
            return arm
        arm.update(score=0, design=0, discovery=0, judgment=0, verified_points=[], discoveries={}, reason=str(exc))
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, ArithmeticError,
            FileNotFoundError, NotADirectoryError) as exc:
        arm['pending'].append(str(exc))
    except OSError as exc:
        arm['issue_source'] = 'read'
        arm['pending'].append(str(exc))
    return arm


def evaluate(trials, benchmark):
    pairs = []
    issues = []
    for task in benchmark['tasks']:
        pair = {key: task[key] for key in ('slug', 'kind', 'mandatory')}
        if not task['mandatory']:
            pair['semantic_points'] = task.get('semantic_points', [])
            pair['coverage'] = task.get('coverage', {})
        for role in ('baseline', 'candidate'):
            arm = pair[role] = score_execution(trials, task, role)
            for reason in arm['pending']:
                issue = dict(slug=task['slug'], role=role, reason=reason)
                if 'issue_source' in arm:
                    issue.update(task_id=arm['task_id'], source=arm['issue_source'])
                issues.append(issue)
        pairs.append(pair)
        a, b = pair['baseline'], pair['candidate']
        if not a.get('shared_inputs_sha256') or not b.get('shared_inputs_sha256'):
            continue
        if a['shared_inputs_sha256'] != b['shared_inputs_sha256']:
            issues.append(dict(slug=task['slug'], reason='共享执行资产不同'))
            b.update(score=None, red_lines=[])
    return summarize(benchmark, pairs, issues)


def mean(values):
    return sum(values)/len(values) if values and all(v is not None for v in values) else None


def summarize(benchmark, pairs, issues):
    fixed = [p for p in pairs if p['mandatory']]
    independent = [p for p in pairs if not p['mandatory']]
    valid = sorted(p['kind'] for p in fixed) == ['known_defect', 'normal'] and len(independent) in (1, 2)
    red_lines = [dict(item, slug=p['slug'], task_id=p['candidate'].get('task_id'))
                 for p in fixed for item in p['candidate'].get('red_lines', [])]
    q = dict(baseline=None, candidate=None)
    breakdown = {}
    reason = '缺少完整题包'
    e = g = g_bounds = efficiency_gain = None
    if valid:
        normal = next(p for p in fixed if p['kind']=='normal')
        defect = next(p for p in fixed if p['kind']=='known_defect')
        for role in q:
            n, f = normal[role], defect[role]
            design = mean([n.get('design'),f.get('design')])
            judgment = mean([n.get('judgment'),f.get('judgment')])
            discovery = f.get('discovery')
            fixed_score = mean([design,discovery,judgment])
            transfer = mean([p[role]['score'] for p in independent])
            breakdown[role] = dict(design=design, judgment=judgment, discovery=discovery,
                                   fixed=fixed_score, independent=transfer)
            if fixed_score is not None and transfer is not None and all(p[role]['score'] is not None for p in fixed):
                q[role] = FIXED_WEIGHT * fixed_score + TRANSFER_WEIGHT * transfer
        reasons = []
        for pair in pairs:
            pair.update(task_efficiency(pair))
            if pair['efficiency_reason']:
                reasons.append(f"{pair['slug']}：{pair['efficiency_reason']}")
        reason = '；'.join(reasons) or None
        if all(pair['e'] is not None for pair in pairs):
            # Equal weight for each speed ratio: a doubling and a halving cancel.
            e = 100 * geometric_mean(pair['e'] / 100 for pair in pairs)
            efficiency_gain = credited_gain(e - 100)
        if None not in q.values():
            # Subtract paired components before weighting so an unchanged fixed
            # score cannot introduce a spurious positive gain at a decision boundary.
            a, b = breakdown['baseline'], breakdown['candidate']
            quality_gain = QUALITY_WEIGHT * (FIXED_WEIGHT * (b['fixed'] - a['fixed'])
                                             + TRANSFER_WEIGHT * (b['independent'] - a['independent']))
            if efficiency_gain is not None:
                g = canonical_gain(quality_gain + EFFICIENCY_WEIGHT * efficiency_gain)
            elif not issues and all(p['efficiency_status'] in ('measured', 'missing_timing') for p in pairs):
                margin = EFFICIENCY_WEIGHT * GAIN_SCALE
                g_bounds = dict(lower=canonical_gain(quality_gain - margin), upper=canonical_gain(quality_gain + margin))
    return dict(schema=benchmark['schema'], pairs=pairs, breakdown=breakdown, q=q, e=e, g=g, g_bounds=g_bounds,
                quality_weight=QUALITY_WEIGHT, efficiency_weight=EFFICIENCY_WEIGHT,
                efficiency_metric="effective_seconds", efficiency_scope="all_operators",
                efficiency_deadband=EFFICIENCY_DEADBAND, efficiency_gain=efficiency_gain,
                efficiency_half_gain=EFFICIENCY_HALF_GAIN,
                efficiency_reason=reason, issues=issues, red_lines=red_lines)
