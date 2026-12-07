"""Score both versions against the same frozen Precision benchmark."""
from .observations import HarnessExecutionFailure, measure, operator_name
from .capability import score
from .efficiency import usage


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
        if task['mandatory']:
            arm.update(usage(trial.get('provenance', {}).get('jobs', [])))
        observation = measure(operator_name(task['slug']), trial)
        arm['case_count'] = observation['case_count']
        arm.update(score(observation, task))
    except HarnessExecutionFailure as exc:
        if not task['mandatory'] and not task.get('semantic_points'):
            arm['pending'].append('独立算子裁判依据不足')
            return arm
        arm.update(score=0, design=0, discovery=0, judgment=0, verified_points=[], discoveries={}, valid_comparisons=0, reason=str(exc))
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


def task_efficiency(pair):
    baseline, candidate = pair['baseline'], pair['candidate']
    if any(arm['score'] is None or not arm.get('valid_comparisons') for arm in (baseline, candidate)):
        return None, '固定算子缺少完整有效的比较'
    if not set(baseline['verified_points']) <= set(candidate['verified_points']):
        return None, '候选未完成基线已验证的设计方向'
    if pair['kind'] == 'known_defect':
        previous, current = set(baseline['discoveries']), set(candidate['discoveries'])
        if not current or not previous <= current:
            return None, 'ScatterAdd 已发现的异常表现不可比'
    if not all(arm.get('card_hours') for arm in (baseline, candidate)):
        return None, 'NPU 卡时不完整'
    return 100 * baseline['card_hours'] / candidate['card_hours'], None


def summarize(benchmark, pairs, issues):
    fixed = [p for p in pairs if p['mandatory']]
    independent = [p for p in pairs if not p['mandatory']]
    valid = sorted(p['kind'] for p in fixed) == ['known_defect', 'normal'] and len(independent) in (1, 2)
    red_lines = [dict(item, slug=p['slug'], task_id=p['candidate'].get('task_id'))
                 for p in fixed for item in p['candidate'].get('red_lines', [])]
    q = dict(baseline=None, candidate=None)
    breakdown = {}
    reason = '缺少完整题包'
    e = g = None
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
                q[role] = .6*fixed_score + .4*transfer
        reasons = []
        for pair in fixed:
            pair['e'], pair['efficiency_reason'] = task_efficiency(pair)
            if pair['efficiency_reason']:
                reasons.append(f"{pair['slug']}：{pair['efficiency_reason']}")
        reason = '；'.join(reasons) or None
        e = mean([pair['e'] for pair in fixed])
        if e is not None and None not in q.values():
            g = .8*(q['candidate']-q['baseline']) + .2*max(-20,min(20,e-100))
    return dict(schema=benchmark['schema'], pairs=pairs, breakdown=breakdown, q=q, e=e, g=g,
                efficiency_reason=reason, issues=issues, red_lines=red_lines)
