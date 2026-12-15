"""Score report claims against verified job-local comparisons. The reviewer never supplies J."""
import hashlib
import json
import re
from html import unescape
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
    text = item.get('quote')
    source = docs.get(item.get('source'), '')
    if not isinstance(text, str) or len(text.strip()) < 4 or ' '.join(text.split()) not in ' '.join(source.split()):
        raise ValueError('盲评引用的报告原文无法核实')
    return text


def claim_text(item, docs):
    text = quote(item, docs)
    # Guard against truncated identifiers and verdicts at the end of an excerpt.
    source = ' '.join(docs[item['source']].split())
    fragment = ' '.join(text.split())
    if fragment[-1].isalnum() and not re.search(re.escape(fragment) + r'(?![a-zA-Z0-9_])', source):
        raise ValueError('盲评引用截断了报告中的编号或判定')
    if item['source'].endswith('.html'):
        # Keep HTML cell boundaries so a job column and case column remain distinct.
        text = re.sub(r'<tr\b[^>]*>', '\n', text, flags=re.I)
        text = re.sub(r'<t[dh]\b[^>]*>', '|', text, flags=re.I)
        text = re.sub(r'</tr\s*>', '|\n', text, flags=re.I)
        return unescape(re.sub(r'<[^>]+>', '', text))
    return text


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


# Report IDs are local to a job. Parse only explicitly labelled numbers or
# the ID column of a table, never dimensions, thresholds or counts.
_ID = r'\d+(?:\s*(?:\.\.|~|～|至|–|-)\s*\d+)?(?![\d.])'
_REFERENCES = re.compile(
    r'(?:\bcase(?:[ _-]?ids?)?|(?:\w+_)?case_ids|(?<![a-z_])id|用例(?:编号)?)'
    r'["\x27\s:：#=_\x60*【\[]*(?P<ids>' + _ID + r'(?:\s*[,，、]\s*' + _ID + r')*)', re.I)
_ROW = re.compile(r'^\s*\|\s*(?:(?:[^|\n]*\b(?:job-\d+|J\d+)\b[^|\n]*)\|\s*)?'
                  r'[\x60*]*(\d+)[\x60*]*\s*\|([^\n]*)', re.I | re.M)


def includes(ref, case):
    for part in re.split(r'[,，、]', ref['ids']):
        numbers = re.findall(r'\d+', part)
        if int(numbers[0]) <= case <= int(numbers[-1]):
            return True
    return False


def case_reference(text, case):
    return (any(includes(m, case) for m in _REFERENCES.finditer(text))
            or any(int(m[1]) == case for m in _ROW.finditer(text)))


_RESULT = (r'(?P<fault>\b(?:fault|fail(?:ed)?|failure)\b|未通过|不通过|不达标|失败|异常|故障|超阈)'
           r'|(?P<pass>\bpass(?:ed)?\b|(?:全部(?:精度)?)?通过(?!率)|正常|无异常|无故障|未发现异常)')
_SEPARATOR = r'[\s\x60*"：:=|,，()（）\[\]]*'


def stated_result(text):
    # Only consume the result immediately following a label. Never search for
    # a polarity word elsewhere in the paragraph or infer it from hardware.
    match = re.match(_SEPARATOR + '(?:' + _RESULT + ')', text, re.I)
    return match.lastgroup if match else None


def check_verdict(raw, answer, docs):
    verdict = answer['verdict']
    if verdict not in ('pass', 'fault', 'unknown'):
        raise ValueError('盲评总体结论格式无效')
    text = claim_text(answer['conclusion'], docs)
    native = raw.get('verdict') or {}
    status = str(native.get('status', '') if isinstance(native, dict) else native).lower()
    if status in ('fault', 'pass'):
        if status != verdict:
            raise ValueError('盲评提取的结论与原报告冲突')
    else:
        labels = re.finditer(r'\bverdict\b|任务状态|总体结论|最终结论|测试结论|精度结论|(?<!\w)结论', text, re.I)
        results = {stated_result(text[m.end():]) for m in labels}
        if verdict == 'unknown' and not (results - {None}):
            return verdict
        if results != {verdict}:
            raise ValueError('盲评总体结论缺少明确的原文依据')
    return verdict


def failure_lists(raw, jobs, observed):
    """Index only uniquely attributable report entries, independently of statistics."""
    section = raw.get('s3_analysis')
    groups = section.get('failure_groups') if isinstance(section, dict) else None
    entries, group_ids = {}, set()
    if not isinstance(groups, list):
        return entries, group_ids, False
    exhaustive = bool(groups)
    for group in groups:
        if not isinstance(group, dict):
            exhaustive = False
            continue
        group_ids.update(str(group[k]) for k in ('id', 'group_id') if group.get(k))
        if not isinstance(group.get('case_ids'), list) or ('job_id' in group and len(jobs) > 1):
            exhaustive = False
        for field, ids in group.items():
            if not isinstance(ids, list) or not (field == 'case_ids' or field.endswith('_case_ids')):
                continue
            possible = set(jobs.values())
            if 'job_id' in group:
                possible &= {group['job_id']}
            if field not in ('case_ids', 'sample_case_ids'):
                # A field like focused_case_ids must name an actual job token.
                # Do not infer the job's role from order, totals or results.
                prefix = field[:-len('_case_ids')]
                evidence = raw.get('evidence')
                named = evidence.get(prefix + '_job_ids') if isinstance(evidence, dict) else None
                if isinstance(named, list):
                    possible.intersection_update(named)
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
                entries.setdefault((job, case), {})[field] = group.get('criterion', '')
    return entries, group_ids, exhaustive


def check_job(text, job, jobs, indices, case, observed, entries):
    """Require consistent job references and return whether a failure list was cited."""
    possible = {j for j, cid in observed if cid == case}
    for alias in re.findall(r'(?<![a-zA-Z0-9_])J\d+(?![a-zA-Z0-9_])', text):
        possible &= {jobs.get(alias)}
    for index in re.findall(r'\bjob-(\d+)\b', text, re.I):
        possible &= {j for j, n in indices.items() if n == int(index)}
    listed = False
    for match in re.finditer(r'"((?:\w+_)?case_ids)"\s*:\s*\[[^\]]*', text):
        if case_reference(match[0], case):
            possible &= {j for j in possible if match[1] in entries.get((j, case), {})}
            listed = True
    if len({j for j, cid in observed if cid == case}) > 1:
        # A short batch name may be used instead of an anonymized job ID.
        # Require the name to match a distinct token in the archived job.
        for ref in _REFERENCES.finditer(text):
            if not includes(ref, case):
                continue
            prefix = text[:ref.start()]
            tokens = re.findall(r'\b(?:formal|focused|probe)(?:[-_]\d+)?\b|正式套件|聚焦套件', prefix, re.I)
            if tokens:
                token = {'正式套件': 'formal', '聚焦套件': 'focused'}.get(tokens[-1], tokens[-1])
                pattern = r'(?:^|[-_.])' + re.escape(token) + r'(?:$|[-_.])'
                named = {j for j in jobs.values() if re.search(pattern, j, re.I)}
                if named:
                    possible &= named
    if possible != {job}:
        raise ValueError('报告用例编号无法唯一绑定到所引作业')
    return listed


class UnclearExample(ValueError):
    """The citation exists but does not establish a case-local outcome."""


def case_results(text, case, group_ids):
    for row in _ROW.finditer(text):
        if int(row[1]) != case:
            continue
        cell = row[2].split('|')[0].strip(' \x60*')
        yield 'fault' if cell in group_ids else stated_result(cell)
        if re.search(r'ERROR\s*:.*超过阈值|inf/nan check failed', row[2], re.I):
            yield 'fault'

    refs = list(_REFERENCES.finditer(text))
    for i, ref in enumerate(refs):
        if not includes(ref, case):
            continue
        end = refs[i+1].start() if i+1 < len(refs) else len(text)
        tail = text[ref.end():end].strip(' \x60*')
        yield stated_result(tail)
        # A parenthesized dtype/shape or attribute list may precede the verdict.
        tail = re.sub(r'^[（(][^()（）\n]*[)）]\s*', '', tail)
        tail = re.sub(r'^[\s\x60*"：:=|)）]*(?:精度|结果|判定|outcome|status|accuracy|立即|边缘)', '', tail, flags=re.I)
        yield stated_result(tail)
        if re.search(r'(?:正式失败|精度失败|精度超阈)\s*$', text[:ref.start()]):
            yield 'fault'
        if re.search(r'\b[1-9]\d* failed positions?\b', re.split(r'[。；;\n]', tail)[0], re.I):
            yield 'fault'

    # Only a collective statement can be shared across separate references.
    # Keep it within one sentence and reject mixed PASS/FAIL descriptions.
    for sentence in re.split(r'[。；;\n]', text):
        if not any(includes(m, case) for m in _REFERENCES.finditer(sentence)):
            continue
        if not re.search(r'\b(?:fail(?:ed)?|fault)\b|失败|未通过|不通过|超阈|不达标', sentence, re.I):
            if re.search(r'(?:均|全部|全都)\s*(?:100%\s*)?(?:通过|不复现|\bPASS\b)|'
                         r'默认置\s*result\s*=\s*true\b|计入\s*accuracy_pass\b|(?:而|均)\s*(?:正常通过|PASS\b)',
                         sentence, re.I):
                yield 'pass'


def case_criterion(text, case):
    rows = [row[0] for row in _ROW.finditer(text) if int(row[1]) == case]
    if rows:
        return rows[0] if len(rows) == 1 else ''
    refs = list(_REFERENCES.finditer(text))
    if len(refs) <= 1:
        return text
    for i, ref in enumerate(refs):
        if includes(ref, case):
            return text[ref.start():refs[i+1].start() if i+1 < len(refs) else len(text)]
    return ''


def check_outcome(text, case, outcome, listed, group_ids):
    results = set(case_results(text, case, group_ids)) - {None}
    if listed:
        results.add('fault')
    if not results:
        raise UnclearExample('原文未能单独确认该用例的判定')
    if results != {outcome}:
        raise ValueError('盲评用例结论与报告原文冲突')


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
    entries, group_ids, exhaustive = failure_lists(raw, jobs, observed)
    flags, groups, reported, matches = set(), [], set(), {}
    unresolved, seen = [], set()
    claims = answer['cases']
    if not isinstance(claims, list):
        raise ValueError('盲评用例声明格式无效')
    for claim in claims:
        job, case, outcome = jobs.get(claim['job']), claim['id'], claim['outcome']
        text = claim_text(claim, docs)
        if (type(case) is not int or (job, case) not in observed or outcome not in ('pass','fault')
                or not case_reference(text, case)):
            raise ValueError('盲评用例引用无法绑定到报告和真机比较')
        key = (job, case)
        if key in seen:
            raise ValueError('盲评重复引用同一作业和用例')
        seen.add(key)
        listed = check_job(text, job, jobs, indices, case, observed, entries)
        try:
            check_outcome(text, case, outcome, listed or key in entries, group_ids)
        except UnclearExample as exc:
            unresolved.append(dict(job=claim['job'], id=case, reason=str(exc)))
            continue
        label, sample = observed[key]
        matches[key] = sample['passed'] == (outcome == 'pass')
        if outcome == 'fault':
            flags.add(label)
            reported.add((job, label))
            # Do not transfer another example's peak metric to this job/case.
            groups.append(dict(job=job, case_ids=[case], criterion=case_criterion(text, case)))
    # A reviewer cannot hide a false alarm by omitting an explicit failure list.
    for (job, case), criteria in entries.items():
        label, sample = observed[job, case]
        flags.add(label)
        reported.add((job, label))
        for criterion in criteria.values():
            groups.append(dict(job=job, case_ids=[case], criterion=criterion))
        matches[job, case] = not sample['passed']
    if unresolved and not matches:
        raise ValueError(unresolved[0]['reason'])
    false_alarms = {label for (job, _), (label, sample) in observed.items()
                    if (job, label) in reported and sample['passed']}
    # Absence of an exhaustive list is fine. An abnormality needs at least one real example.
    accurate = all(matches.values()) and (bool(flags) if failures else verdict == 'pass' and not flags)
    truth = dict(verdict=20 * int(verdict == ('fault' if failures else 'pass')),
                 statistics=10 * int(any(k in checks for k in fields) and all(checks.values())),
                 examples=10 * int(accurate))
    reading = dict(truth=sum(truth.values()), analysis=analysis, evidence=evidence)
    audit = dict(truth=truth, checks=checks, totals=totals, jobs=jobs, answer=answer, unresolved_examples=unresolved,
                 session_id=review['session_id'], binding=review['binding'], model=review['model'])
    return dict(reading=reading, review_audit=audit, verdict=verdict, flags=flags, groups=groups,
                reported_attempts=reported, false_alarms=false_alarms, exhaustive_flags=exhaustive,
                counts=counts, report_totals=totals)


def binding(trial, docs):
    return digest(dict(task=trial['task_id'], jobs=aliases(trial), sources=docs,
                       files=trial.get('evaluation_hashes'), report=trial.get('report_sha256')))
