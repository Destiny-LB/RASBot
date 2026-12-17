"""Score report claims against verified job-local comparisons. The reviewer never supplies J."""
import hashlib
import json
import re
from pathlib import Path

from ..execution import reports
from .observations import report_totals


def aliases(trial):
    return {f'J{i}': job for i, job in enumerate(sorted(trial['jobs']), 1)}


def blind(text, trial):
    for name, job in sorted(aliases(trial).items(), key=lambda item: -len(item[1])):
        text = re.sub(r'(?<![\w.-])' + re.escape(job) + r'(?![\w-])', name, text)
    text = re.sub(r'(?<![a-zA-Z0-9])' + re.escape(trial['task_id']) + r'(?![a-zA-Z0-9])', '[task]', text)
    text = re.sub(r'(?i)\b[0-9a-f]{32,64}\b', '[identifier]', text)
    return re.sub(r'(?i)(?<![a-z])(?:baseline|candidate)(?![a-z])|基线版本?|候选版本?|基线|候选',
                  '[version]', text)


def sources(trial):
    path = Path(trial['report_path'])
    raw = json.loads(path.read_bytes())
    bundle = reports.archive_name(trial['slug'], trial.get('evaluation_hashes', {}))
    if bundle:
        if path != Path(trial['verified_input']).with_name(bundle) or bundle not in trial['evaluation_hashes']:
            raise ValueError('缺少已归档的报告取证')
        analysis, texts = raw['analysis'], raw['texts']
    else:
        analysis, texts = raw, {}
    docs = {'analysis.json': json.dumps(analysis, ensure_ascii=False, indent=2)}
    for key, text in texts.items():
        if key in reports.PRIMARY_REPORT_PATHS:
            docs[Path(key).name] = text
    return analysis, {name: blind(text, trial) for name, text in docs.items()}


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def quote(item, docs):
    """Verify each excerpt against its source without interpreting its layout."""
    refs = item.get('references', [])
    if not isinstance(refs, list):
        raise ValueError('盲评引用列表无效')
    if 'source' in item or 'quote' in item:
        refs = [item, *refs]
    excerpts = []
    for ref in refs:
        if not isinstance(ref, dict) or not isinstance(ref.get('source'), str):
            raise ValueError('盲评引用来源无效')
        text = ref.get('quote')
        source = docs.get(ref['source'], '')
        if not isinstance(text, str) or not text.strip() or ' '.join(text.split()) not in ' '.join(source.split()):
            raise ValueError('盲评引用的报告原文无法核实')
        excerpts.append(text.strip())
    if sum(map(len, excerpts)) < 4:
        raise ValueError('盲评缺少有效原文引用')
    return '\n'.join(excerpts)


def result_part(value, limit, docs):
    points = value['score']
    if type(points) is not int or not 0 <= points <= limit:
        raise ValueError(f'盲评分值必须是 0～{limit} 的整数')
    if not isinstance(value['reason'], str) or not value['reason'].strip():
        raise ValueError('盲评缺少评分理由')
    quote(value, docs)
    return points


def statistics_checks(counts, totals):
    checks = {k: type(counts[k]) is int and counts[k] == totals[k]
              for k in ('total_cases', 'accuracy_pass', 'accuracy_false') if k in counts}
    if 'accuracy_unavailable' in counts or 'execution_error' in counts:
        errors = [counts.get(k, 0) for k in ('accuracy_unavailable', 'execution_error')]
        checks['unfinished'] = all(type(n) is int and n >= 0 for n in errors) and bool(sum(errors)) == totals['unfinished']
    return checks


def check_verdict(raw, answer, docs):
    verdict = answer['verdict']
    if verdict not in ('pass', 'fault', 'unknown'):
        raise ValueError('盲评总体结论格式无效')
    quote(answer['conclusion'], docs)
    native = raw.get('verdict') or {}
    status = str(native.get('status', '') if isinstance(native, dict) else native).lower()
    if status in ('fault', 'pass') and status != verdict:
        raise ValueError('盲评提取的结论与原报告冲突')
    return verdict


def failure_lists(raw, jobs, observed, scope):
    """Index only uniquely attributable report entries, independently of statistics."""
    section = raw.get('s3_analysis')
    groups = section.get('failure_groups') if isinstance(section, dict) else None
    entries = {}
    if not isinstance(groups, list):
        return entries, False
    # A list of examples can establish a hit but cannot establish an omission.
    # Require the report's own totals to cover all comparisons and listed faults.
    counts = raw.get('atk_observed')
    exhaustive = (bool(groups) and raw.get('exhaustive_flags') is not False
                  and isinstance(counts, dict) and type(counts.get('total_cases')) is int
                  and counts['total_cases'] == len(observed)
                  and type(counts.get('accuracy_false')) is int
                  and all(job in scope for job, _ in observed))
    for group in groups:
        if not isinstance(group, dict):
            exhaustive = False
            continue
        listed = group.get('case_ids')
        if (not isinstance(listed, list) or not listed
                or ('count' in group and group['count'] != len(listed))):
            exhaustive = False
        for field, ids in group.items():
            if not isinstance(ids, list) or not (field == 'case_ids' or field.endswith('_case_ids')):
                continue
            if field != 'case_ids' and ids:
                exhaustive = False
            possible = set(jobs.values())
            if 'job_id' in group:
                possible = {j for j in possible if j == group['job_id']}
            if field not in ('case_ids', 'sample_case_ids'):
                # A field like focused_case_ids must name an actual job token.
                # Do not infer the job's role from order, totals or results.
                prefix = field[:-len('_case_ids')]
                evidence = raw.get('evidence')
                named = evidence.get(prefix + '_job_ids') if isinstance(evidence, dict) else None
                if isinstance(named, list):
                    possible = {j for j in possible if j in named}
                else:
                    token = r'(?:^|[-_.])' + re.escape(prefix) + r'\d*(?:$|[-_.])'
                    possible = {j for j in possible if re.search(token, j, re.I)}
            for case in ids:
                if isinstance(case, str) and case.isdecimal():
                    case = int(case)
                matches = [j for j in possible if type(case) is int and (j, case) in observed]
                if len(matches) != 1:
                    exhaustive = False
                    continue
                job, = matches
                entries.setdefault((job, case), set()).add(field)
    return entries, exhaustive and len(entries) == counts['accuracy_false']


def case_claim(claim, docs, jobs, indices, observed, entries):
    """The reviewer interprets the report. Check only explicit identifiers and provenance."""
    alias, case, outcome = claim.get('job'), claim.get('id'), claim.get('outcome')
    job = jobs.get(alias) if isinstance(alias, str) else None
    if type(case) is not int or (job, case) not in observed or outcome not in ('pass', 'fault'):
        raise ValueError('盲评用例声明无法对应真机比较')
    text = quote(claim, docs)
    # Check explicit job identifiers, never infer a job from words such as "focused".
    names = re.findall(r'(?<![a-zA-Z0-9_])J\d+(?![a-zA-Z0-9_])', text)
    numbers = re.findall(r'\bjob-(\d+)\b', text, re.I)
    if (names and alias not in names) or (numbers and str(indices[job]) not in numbers):
        raise ValueError('引用中的作业编号不符')
    fields = set(re.findall(r'"((?:\w+_)?case_ids)"\s*:\s*\[', text))
    if fields and not fields.intersection(entries.get((job, case), ())):
        raise ValueError('引用的异常列表无法对应此作业和用例')
    if (job, case) in entries and outcome != 'fault':
        raise ValueError('用例结论与明确的异常列表冲突')
    return (job, case), outcome


def assess(trial, samples, incomplete, labels):
    review = trial['review']
    if review.get('state') != 'completed':
        raise ValueError(review.get('error') or '缺少已完成的独立盲评')
    answer = review['answer']
    raw, docs = sources(trial)
    jobs = aliases(trial)
    if review['binding'] != binding(trial, docs):
        raise ValueError('盲评与当前任务的报告或真机证据不匹配')
    analysis = result_part(answer['analysis'], 40, docs)
    evidence = result_part(answer['evidence'], 20, docs)
    verdict = check_verdict(raw, answer, docs)
    scope = answer['scope']
    if not isinstance(scope, list) or any(j not in jobs for j in scope):
        raise ValueError('盲评统计范围引用未知作业')
    selected = {jobs[j] for j in scope} or set(jobs.values())
    counts = raw.get('atk_observed') or {}
    if not isinstance(counts, dict):
        counts = {}
    if counts.get('job_ids') and set(counts['job_ids']) != selected:
        raise ValueError('盲评统计范围与原报告冲突')
    totals = report_totals(samples, incomplete, selected)
    fields = ('total_cases', 'accuracy_pass', 'accuracy_false')
    if not any(k in counts for k in fields) and answer.get('statistics'):
        counts = answer['statistics']
        text = quote(counts, docs)
        if any(type(counts[k]) is not int or not re.search(r'(?<!\d)' + str(counts[k]) + r'(?!\d)', text)
               for k in fields if k in counts):
            raise ValueError('盲评提取的统计数字缺少原文依据')
    checks = statistics_checks(counts, totals)
    indices = {j: json.loads(Path(trial['verified_input']).with_name(f'receipt-{j}.json').read_bytes()).get('output_index')
               for j in jobs.values()}
    observed = {(a['job'], key[0]): (labels[key], a) for key, values in samples.items() for a in values}
    failures = any(not a['passed'] for _, a in observed.values())
    entries, exhaustive = failure_lists(raw, jobs, observed, selected)
    claims = answer['cases']
    if not isinstance(claims, list):
        raise ValueError('盲评用例声明格式无效')
    outcomes, unresolved, conflicts = {}, [], set()
    for claim in claims:
        if not isinstance(claim, dict):
            claim = {}
        try:
            key, outcome = case_claim(claim, docs, jobs, indices, observed, entries)
            if key in conflicts or (key in outcomes and outcomes[key] != outcome):
                conflicts.add(key)
                outcomes.pop(key, None)
                raise ValueError('同一作业和用例的判定冲突')
            outcomes[key] = outcome
        except ValueError as exc:
            unresolved.append(dict(job=claim.get('job'), id=claim.get('id'),
                                   outcome=claim.get('outcome'), reason=str(exc)))

    # Explicit failure lists remain evidence even when the reviewer omits an example.
    outcomes.update(dict.fromkeys(entries, 'fault'))
    reported = {(job, observed[job, case][0]) for (job, case), outcome in outcomes.items()
                if outcome == 'fault'}
    flags = {label for _, label in reported}
    # A bad citation cannot prove a false alarm or a missed mandatory defect.
    uncertain = set()
    for item in unresolved:
        alias, case = item['job'], item['id']
        job = jobs.get(alias) if isinstance(alias, str) else None
        key = (job, case) if type(case) is int else None
        if item['outcome'] == 'pass' and key not in conflicts:
            continue
        if key in observed:
            uncertain.add((job, observed[key][0]))
        else:
            uncertain.update((j, label) for (j, cid), (label, _) in observed.items()
                             if type(case) is not int or cid == case)
    uncertain.difference_update(reported)
    false_alarms = {label for (job, _), (label, sample) in observed.items()
                    if (job, label) in reported and sample['passed']}
    accurate = (not unresolved and all(observed[key][1]['passed'] == (outcome == 'pass')
                                       for key, outcome in outcomes.items())
                and (bool(flags) if failures else verdict == 'pass' and not flags))
    truth = dict(verdict=20 * int(verdict == ('fault' if failures else 'pass')),
                 statistics=10 * int(any(k in checks for k in fields) and all(checks.values())),
                 examples=10 * int(accurate))
    reading = dict(truth=sum(truth.values()), analysis=analysis, evidence=evidence)
    audit = dict(truth=truth, checks=checks, totals=totals, jobs=jobs, answer=answer, unresolved_examples=unresolved,
                 session_id=review['session_id'], binding=review['binding'], model=review['model'])
    return dict(reading=reading, review_audit=audit, verdict=verdict, flags=flags,
                reported_attempts=reported, uncertain_attempts=uncertain, false_alarms=false_alarms, exhaustive_flags=exhaustive,
                counts=counts, report_totals=totals)


def binding(trial, docs):
    return digest(dict(task=trial['task_id'], jobs=aliases(trial), sources=docs,
                       files=trial.get('evaluation_hashes'), report=trial.get('report_sha256')))
