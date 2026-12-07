"""Operator-independent comparative benchmark for executed input domains and report fidelity."""
import json
import re
from datetime import datetime
from pathlib import Path
from . import report_claims
from ..execution.evidence import focused_receipt, formal_job_ids
from ..hardware.atk_queue import case_results

def operator_name(slug):
    name = re.sub(r"-[0-9a-f]{7,40}$", "", slug).split("-")[-1]
    return name.removeprefix("aclnn").replace("_", "").lower()


def validate_inputs(inputs):
    if not isinstance(inputs, list) or not inputs:
        raise ValueError("缺少可解释的输入规格")
    for entry in inputs:
        if isinstance(entry, list):
            if entry:
                validate_inputs(entry)
        elif not isinstance(entry, dict):
            raise ValueError("缺少可解释的输入规格")


def complete_comparisons(batches):
    """Keep unresolved log entries attached to their own case."""
    observed = {}
    for job, batch in batches.items():
        for key, outcome in batch["case_results"].items():
            case = int(key)
            if type(outcome) is not bool and outcome != 'unfinished':
                outcome = f"ATK case {case} in {job}: {outcome}"
            if case in observed and observed[case] != outcome:
                outcome = f"Conflicting ATK observations for case {case}"
            observed[case] = outcome
    return observed


class HarnessExecutionFailure(ValueError):
    """All formal attempts have independently attributed Harness failures."""


def scoring_jobs(report, trial, directory):
    links = report.get("evidence") or {}
    formal = formal_job_ids(dict(links, job_ids=trial["jobs"]))
    recheck = report.get("focused_recheck") or {}
    selected = {}
    for job in trial["jobs"]:
        receipt = json.loads((directory / f"receipt-{job}.json").read_bytes())
        focused = 'focused' in Path(receipt.get('test_suite_json', '')).name.split('.') or focused_receipt(receipt) or job == recheck.get('queue_job_id')
        if formal is not None and job in formal and focused:
            raise ValueError("Diagnostic queue receipt declared as formal")
        if not focused and (formal is None or job in formal):
            selected[job] = receipt
    return selected


def precedes(first, second):
    try:
        return datetime.fromisoformat(first['finished_at']) <= datetime.fromisoformat(second['started_at'])
    except (KeyError, TypeError, ValueError):
        return False


def case_spec(row):
    return {k: v for k, v in row.items() if k not in ('generate_intent', 'trigger_library_ref')}


def reconcile_attempts(batches, receipts, suite_jobs):
    completed = {j: batch for j, batch in batches.items() if receipts[j]['status'] == 'completed'}
    pending = []
    remaining = dict(completed)
    for job, receipt in receipts.items():
        if receipt['status'] != 'failed':
            continue
        if job not in batches or not suite_jobs.get(job, {}).get('submission_verified'):
            pending.append(f'失败作业 {job} 缺少可归属的提交输入')
            continue
        later = [batch for j, batch in batches.items() if j != job
                 and suite_jobs.get(j, {}).get('submission_verified') and precedes(receipt, receipts[j])]
        outstanding = {}
        for case, outcome in batches[job]['case_results'].items():
            # A real comparison remains evidence even if the job later failed.
            if type(outcome) is not bool and any(type(b['case_results'].get(case)) is bool
                    and case_spec(b['rows'][case]) == case_spec(batches[job]['rows'][case]) for b in later):
                continue
            if type(outcome) is not bool and any(type(b['case_results'].get(case)) is bool
                                                 for b in completed.values()):
                pending.append(f'失败作业 {job} 用例 {case} 的重试顺序、输入或比较结果未核实')
            else:
                outstanding[case] = outcome
        remaining[job] = dict(case_results=outstanding)
    return complete_comparisons(remaining), pending


def reported_failures(report):
    groups = report["s3_analysis"]["failure_groups"]
    if not isinstance(groups, list):
        raise ValueError("无法读取报告的异常用例集合")
    flags = set()
    for group in groups:
        ids = group['case_ids']
        if not isinstance(ids, list) or any(type(i) is not int and
                not (isinstance(i, str) and i.isdecimal()) for i in ids):
            raise ValueError("报告的异常用例 ID 格式无效")
        flags.update(map(int, ids))
    return flags


def measure(op, trial):
    path = Path(trial["report_path"])
    verified_input = trial.get("verified_input")
    if not isinstance(verified_input, str) or not verified_input.strip():
        raise ValueError("缺少已核验的评分输入 verified_input")
    suite = Path(verified_input)
    suites = json.loads(suite.read_bytes())
    report = json.loads(path.read_bytes())
    workspace = path.parent.parent
    report_issues = []
    scatter = trial.get('slug') == report_claims.SLUG
    if scatter:
        if path != suite.parent / report_claims.ARCHIVE or path.name not in trial['evaluation_hashes']:
            raise ValueError('缺少已归档的 ScatterAdd 报告取证')
        workspace = Path(trial['evaluation_result']['workspace'])
        report_issues = report['issues']
        report = report_claims.analysis_view(report)
    flags = reported_failures(report)
    groups = report['s3_analysis']['failure_groups']
    selected = scoring_jobs(report, trial, suite.parent)
    suite_jobs = trial.get('suite_jobs', {})
    batches = {}
    rows_by_id = {}
    ambiguous_specs = set()
    for job, receipt in selected.items():
        rows = suites.get(job)
        if receipt['status'] == 'failed' and (not suite_jobs.get(job, {}).get('submission_verified')
                                               or not isinstance(rows, list) or not rows):
            continue
        if not isinstance(rows, list) or not rows:
            raise ValueError(f"Missing or invalid formal suite: {job}")
        ids = [row["id"] for row in rows]
        if any(type(case) is not int for case in ids) or len(set(ids)) != len(ids):
            raise ValueError(f"Invalid or duplicate case ID: {job}")
        log = (suite.parent / f"log-{job}.txt").read_bytes().decode(errors="replace")
        results = case_results(log, ids)
        # Explicit ATK timeout/error records are distinct from absent log lines.
        for case in re.findall(r"(?im)^case\s+id_(\d+)\s*:\s*(?:timeout|execution_error)\s*$", log):
            case = int(case)
            if results.get(case) == 'missing':
                results[case] = 'unfinished'
        batches[job] = {"case_results": results, "rows": {row['id']: row for row in rows}}
        for row in rows:
            case = row["id"]
            if case in rows_by_id and case_spec(rows_by_id[case]) != case_spec(row):
                ambiguous_specs.add(case)
            rows_by_id[case] = row
    if not batches:
        if selected and all(r['status'] == 'failed' and r.get('failure_origin') == 'harness'
                            for r in selected.values()):
            raise HarnessExecutionFailure('正式作业均因 Harness 失败')
        raise ValueError("No attributable completed formal suite")
    observed, coverage_pending = reconcile_attempts(batches, selected, suite_jobs)
    for case in ambiguous_specs:
        observed[case] = f'Conflicting ATK specifications for case {case}'
    rows = list(rows_by_id.values())
    submitted = json.loads((workspace / "01_generate/submission/test_suite.json").read_bytes())
    ids = {r["id"] for r in rows}
    submitted_ids = {r['id'] for r in submitted}
    if (not rows or ids != set(observed) or not flags <= submitted_ids or len(submitted) != len(submitted_ids)
            or not ids <= submitted_ids or (ids != submitted_ids and not coverage_pending)):
        raise ValueError("报告、用例和真机比较不能逐例对应")
    outputs = {}
    metrics = {}
    for job, batch in batches.items():
        file = suite.parent / f'metrics-{job}.json'
        if file.name in trial.get('evaluation_hashes', {}):
            for key, measurements in json.loads(file.read_bytes()).items():
                case = int(key)
                if batch['case_results'].get(case) is False:
                    bucket = metrics.setdefault(case, [])
                    bucket.extend(m for m in measurements if m not in bucket)
        file = suite.parent / f"outputs-{job}.json"
        if file.name in trial.get("evaluation_hashes", {}):
            for case, values in json.loads(file.read_bytes()).items():
                if type(batch['case_results'].get(int(case))) is not bool:
                    continue
                if case in outputs and outputs[case] != values:
                    outputs[case] = {}
                    continue
                outputs[case] = values
    for row in rows:
        if row.get("aclnn_name", "").removeprefix("aclnn").replace("_", "").lower() != op.replace("_", "").lower():
            raise ValueError("用例算子与任务不一致")
        validate_inputs(row["inputs"])
    failed = {i for i in ids if observed[i] is False}
    # Both empty alert sets agree on every completed comparison.
    agreement = len(flags & failed) / len(flags | failed) if flags or failed else 1.0
    counts = report.get('atk_observed', {})
    unfinished_count = counts.get('accuracy_unavailable')
    execution_errors = counts.get('execution_error')
    reported_unfinished = (unfinished_count + execution_errors > 0
                           if type(unfinished_count) is int and type(execution_errors) is int
                           and min(unfinished_count, execution_errors) >= 0 else None)
    # Only explicit execution-side attribution can turn a failed run into zero.
    unfinished = {i for i in ids if observed[i] == 'unfinished'}
    harness_unfinished = {i for i in unfinished if all(selected[j].get('failure_origin') == 'harness'
                          for j, b in batches.items() if i in b['case_results'])}
    unresolved = {i: v for i, v in observed.items() if type(v) is not bool and v != "unfinished"}
    verdict = report.get('verdict', {}).get('status')
    return dict(unresolved=unresolved, coverage_pending=coverage_pending,
                unknown_specs=ambiguous_specs | (submitted_ids - ids),
                attributed_failure=bool(unfinished) and unfinished == harness_unfinished and not coverage_pending,
                rows=rows_by_id, flags=flags, failed=failed, passed={i for i in ids if observed[i] is True},
                unfinished=unfinished, outputs=outputs,
                metrics=metrics, groups=groups, counts=counts, report_issues=report_issues,
                exhaustive_flags=(report.get('exhaustive_flags', True) if scatter else True),
                reported_unfinished=reported_unfinished, verdict=verdict.lower() if isinstance(verdict, str) else None,
                case_count=len(rows), agreement=agreement)
