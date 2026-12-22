"""Operator-independent comparative benchmark for executed input domains and report fidelity."""
import json
import re
from collections import defaultdict
from pathlib import Path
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
        if info.get("submission_verified") is not True or not isinstance(rows, list) or not rows:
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
    if trial["slug"] == reports.SLUG and "nonfinite_sha256" in trial:
        from ..execution.archive import nonfinite_evidence
        failures = {(a["job"], str(case)): a for (case, _), group in samples.items()
                    for a in group if not a["passed"]}
        for job, data in nonfinite_evidence(trial).items():
            for case, metrics in data["cases"].items():
                if (job, case) not in failures:
                    raise ValueError("补充指标未对应到原作业的失败用例")
                failures[job, case]["metrics"].extend(metrics)
    report = reports.read_archive(trial)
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
                  non_deterministic=fluctuating, skipped=skipped, report_issues=report["issues"],
                  case_count=len({spec for _, spec in samples}))
    review = trial.get('review')
    if not review:
        raise ValueError('缺少独立盲评结果')
    if review.get('state') == 'failed':
        # A failed review blocks Q, but verified comparisons still support F and E.
        if trial['slug'] == reports.SLUG:
            result.update(scatter_claims(report['analysis'], trial, samples, labels))
        return dict(result, review_error=review.get('error') or '独立盲评待判')
    from .judgment import assess
    result.update(assess(trial, samples, incomplete, labels, report))
    return result
