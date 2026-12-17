"""Operator-independent comparative benchmark for executed input domains and report fidelity."""
import json
import re
from collections import defaultdict
from pathlib import Path
from . import legacy_metrics, report_claims
from ..execution import reports
from ..hardware.atk_log_summary import comparisons, input_key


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


class HarnessExecutionFailure(ValueError):
    """All attempts have independently attributed Harness failures."""


def task_observations(op, trial, directory, suites):
    """Bind each comparison to its own job, submitted input, outputs and metrics."""
    def optional(name):
        return json.loads((directory / name).read_bytes()) if name in trial.get("evaluation_hashes", {}) else {}

    samples = defaultdict(list)
    incomplete = {}
    receipts = []
    skipped = []
    for job in sorted(trial["jobs"]):
        receipt = json.loads((directory / f"receipt-{job}.json").read_bytes())
        receipts.append(receipt)
        if receipt["status"] not in ("completed", "failed"):
            continue
        if receipt["status"] == "completed" and receipt.get("result_exit_code") not in (None, 0):
            skipped.append(f"{job} 退出码异常")
            continue
        info = trial.get("suite_jobs", {}).get(job, {})
        rows = suites.get(job)
        if (("suite_jobs" in trial and info.get("submission_verified") is not True)
                or not isinstance(rows, list) or not rows):
            skipped.append(f"{job} 无法核实提交时的用例")
            continue
        if info.get("missing_log"):
            skipped.append(f"{job} 缺少日志")
            continue
        ids = [row.get("id") if isinstance(row, dict) else None for row in rows]
        if any(type(i) is not int for i in ids) or len(set(ids)) != len(ids):
            skipped.append(f"{job} 用例编号无效或重复")
            continue
        markers = optional(f"markers-{job}.json")
        log = (directory / f"log-{job}.txt").read_bytes()
        results = comparisons(log, ids, markers.get("invalid", []), markers.get("failed", []))
        outputs = optional(f"outputs-{job}.json")
        metrics = optional(f"metrics-{job}.json")
        recovered, workbook = {}, None
        if (op.lower() == 'scatteradd' and info.get('submission_verified') and not info.get('overflow_checked')
                and f'metrics-{job}.json' in trial.get('evaluation_hashes', {})
                and any(result is False and str(i) not in metrics for i, result in results.items())):
            recovered, workbook = legacy_metrics.recover_overflow(trial, job, receipt, log, results, metrics)
            metrics.update(recovered)
        for row in rows:
            case = row["id"]
            key = (case, input_key(row))
            outcome = results[case]
            if type(outcome) is not bool:
                incomplete.setdefault(key, {})[job] = outcome
                continue
            if row.get("aclnn_name", "").removeprefix("aclnn").replace("_", "").lower() != op.replace("_", "").lower():
                raise ValueError("用例算子与任务不一致")
            validate_inputs(row["inputs"])
            samples[key].append(dict(job=job, row=row, passed=outcome,
                                     output=outputs.get(str(case), {}).get("0") or {},
                                     metrics=metrics.get(str(case), []) if not outcome else []))
            if str(case) in recovered:
                samples[key][-1]['workbook_sha256'] = workbook
    if not samples:
        if receipts and all(r["status"] == "failed" and r.get("failure_origin") == "harness" for r in receipts):
            raise HarnessExecutionFailure("全部作业均因 Harness 失败")
        raise ValueError("没有可核验的有效精度比较" + ("，" + skipped[0] if skipped else ""))
    return samples, incomplete, skipped


def report_scope(report, jobs):
    """Optional job references scope the report's own counts, never evidence collection."""
    evidence = report.get("evidence")
    counts = report.get("atk_observed")
    for source, field in ((counts, "job_ids"), (evidence, "formal_job_ids")):
        ids = source.get(field) if isinstance(source, dict) else None
        if isinstance(ids, list) and ids and all(isinstance(j, str) and j in jobs for j in ids):
            return set(ids)
    # A summary can name one particular batch even if the evidence list
    # references every job. Never infer a role from a filename or batch size.
    verdict = report.get("verdict")
    summary = str(verdict.get("summary", "") if isinstance(verdict, dict) else "")
    named = {job for job in jobs if re.search(r"(?<![A-Za-z0-9_.-])" + re.escape(job)
                                              + r"(?![A-Za-z0-9_.-])", summary)}
    if len(named) == 1:
        return named
    ids = evidence.get("job_ids") if isinstance(evidence, dict) else None
    if isinstance(ids, list) and ids and all(isinstance(j, str) and j in jobs for j in ids):
        return set(ids)
    return set(jobs)


def report_totals(samples, incomplete, scope):
    results = {}
    for key, attempts in samples.items():
        outcomes = {a["passed"] for a in attempts if a["job"] in scope}
        if outcomes:
            results[key] = outcomes
    errors = {key for key, jobs in incomplete.items() if key not in results and
              any(j in scope and status in ("execution_error", "accuracy_unavailable") for j, status in jobs.items())}
    return dict(total_cases=len(results) + len(errors), accuracy_pass=sum(v == {True} for v in results.values()),
                accuracy_false=sum(False in v for v in results.values()), unfinished=bool(errors))


def reported_failures(report):
    groups = report["s3_analysis"]["failure_groups"]
    if not isinstance(groups, list):
        raise ValueError("无法读取报告的异常用例集合")
    flags = set()
    for group in groups:
        ids = group.get("case_ids") if isinstance(group, dict) else None
        if ids is None:
            raise ValueError("报告异常分组缺少可核验的用例编号 case_ids")
        if not isinstance(ids, list) or any(type(i) is not int and
                not (isinstance(i, str) and i.isdecimal()) for i in ids):
            raise ValueError("报告的异常用例 ID 格式无效")
        flags.update(map(int, ids))
    return flags


def comparisons_for(op, trial):
    verified_input = trial.get("verified_input")
    if not isinstance(verified_input, str) or not verified_input.strip():
        raise ValueError("缺少已核验的评分输入 verified_input")
    suite = Path(verified_input)
    suites = json.loads(suite.read_bytes())
    return task_observations(op, trial, suite.parent, suites)


def scatter_claims(report, trial, samples, labels):
    """Use only unambiguous structured claims when a blind reading is unavailable."""
    from .judgment import aliases, failure_lists
    observed = {(a['job'], key[0]): labels[key] for key, group in samples.items() for a in group}
    entries, exhaustive = failure_lists(report, aliases(trial), observed, report_scope(report, trial['jobs']))
    reported = {(job, observed[job, case]) for job, case in entries}
    verdict = report.get('verdict')
    if isinstance(verdict, dict):
        verdict = verdict.get('status')
    return dict(reported_attempts=reported, flags={label for job, label in reported},
                verdict=str(verdict).lower(), exhaustive_flags=exhaustive)


def measure(op, trial):
    samples, incomplete, skipped = comparisons_for(op, trial)
    path = Path(trial["report_path"])
    suite = Path(trial["verified_input"])
    report = json.loads(path.read_bytes())
    report_issues = []
    scatter = trial.get('slug') == reports.SLUG
    bundle = reports.archive_name(trial.get('slug'), trial.get('evaluation_hashes', {}))
    if bundle:
        if path != suite.parent / bundle or bundle not in trial['evaluation_hashes']:
            raise ValueError('缺少已归档的报告取证')
        report_issues = report['issues']
        if 'review' not in trial:
            if scatter:
                try:
                    report = report_claims.analysis_view(report)
                except ValueError as exc:
                    report_issues.append(str(exc))
                    report = {}
            else:
                report = report['analysis']
    # IDs are local to a batch. Qualify only reused IDs with different inputs.
    by_id = defaultdict(list)
    for key in samples:
        by_id[key[0]].append(key)
    labels = {key: case if len(keys) == 1 else f"{samples[key][0]['job']}:{case}"
              for case, keys in by_id.items() for key in keys}
    observations = {labels[k]: attempts for k, attempts in samples.items()}
    rows = {case: attempts[0]["row"] for case, attempts in observations.items()}
    failed = {case for case, attempts in observations.items() if any(not a["passed"] for a in attempts)}
    fluctuating = {case for case in failed if any(a["passed"] for a in observations[case])}
    result = dict(rows=rows, samples=observations, failed=failed, passed=set(rows) - failed,
                  non_deterministic=fluctuating, skipped=skipped, report_issues=report_issues,
                  case_count=len({spec for _, spec in samples}))
    if 'review' in trial:
        if trial['review'].get('state') == 'failed':
            # A failed review blocks Q, but verified comparisons still support F and E.
            if scatter:
                raw = report.get('analysis') if bundle else report
                result.update(scatter_claims(raw or {}, trial, samples, labels))
            return dict(result, review_error=trial['review'].get('error') or '独立盲评待判')
        from .judgment import assess
        result.update(assess(trial, samples, incomplete, labels))
        return result
    # Direct inspection of archived runs predating blind review. Never used to assign J.
    scope = report_scope(report, trial["jobs"])
    if scatter:
        result.update(scatter_claims(report, trial, samples, labels))
        flags = result['flags']
    else:
        flags = set()
        for case in reported_failures(report):
            keys = by_id.get(case, [])
            if len(keys) > 1:
                keys = [k for k in keys if any(a["job"] in scope for a in samples[k])]
            if len(keys) != 1:
                report_issues.append(f"报告异常用例 {case} 无法唯一对应真机输入")
                continue
            flags.add(labels[keys[0]])
    counts = report.get("atk_observed")
    if not isinstance(counts, dict):
        counts = {}
    unfinished_count = counts.get("accuracy_unavailable")
    execution_errors = counts.get("execution_error")
    reported_unfinished = (unfinished_count + execution_errors > 0
                           if type(unfinished_count) is int and type(execution_errors) is int
                           and min(unfinished_count, execution_errors) >= 0 else None)
    verdict = report.get("verdict")
    if isinstance(verdict, dict):
        verdict = verdict.get("status")
    section = report.get("s3_analysis")
    result.update(flags=flags,
                groups=section.get("failure_groups", []) if isinstance(section, dict) else [], counts=counts,
                report_totals=report_totals(samples, incomplete, scope),
                exhaustive_flags=result.get("exhaustive_flags", True),
                reported_unfinished=reported_unfinished, verdict=verdict.lower() if isinstance(verdict, str) else None)
    return result
