"""Internal result semantics and live-task integrity; no external artifact importer."""
import hashlib
import json
import re
from pathlib import Path

VERSION = 'reliability-evidence'
PRIMARY_REPORT_PATHS = (
    "03_report/precision_fault_report.html",
    "03_report/precision_fault_report.md",
)


def comparison_count(report):
    observed = report.get("atk_observed") if isinstance(report, dict) else None
    if isinstance(observed, dict):
        counts = [observed.get(key) for key in ("accuracy_pass", "accuracy_false")]
        if all(type(value) is int and value >= 0 for value in counts):
            return sum(counts)
    return None


def _round_completion(record, recheck):
    """Return execution status and supporting detail, without grading accuracy."""
    status = record.get("status")
    queue = record.get("queue_status")
    unsuccessful = ("failed", "blocked", "incomplete", "cancelled", "interrupted")
    if status in unsuccessful or queue in unsuccessful:
        return "failed", str(record.get("reason_code") or (queue if queue in unsuccessful else status))
    if record.get("unexecuted_ids"):
        return "incomplete", "存在未执行用例"
    if (status in ("not_started", "skipped") and not queue and not record.get("queue_job_id")
            and not record.get("atk_observed") and not record.get("success")):
        return "not_started", ""

    observed = record.get("atk_observed", {})
    if not isinstance(observed, dict):
        return "unknown", "缺少可核验的比较计数"
    if observed.get("execution_error", 0) != 0:
        return "incomplete", "存在执行错误的用例"
    unavailable = observed.get("accuracy_unavailable", 0)
    if type(unavailable) is not int or unavailable < 0:
        return "unknown", "缺少可核验的比较计数"

    compared = comparison_count(record)
    executed = compared + unavailable if compared is not None else None
    counts = [record["planned"]] if "planned" in record else []
    if "total_cases" in observed:
        counts.append(observed["total_cases"])
    if recheck and "total" in record:
        counts.append(record["total"])
        passed, failed = record.get("pass"), record.get("fail")
        if all(type(n) is int and n >= 0 for n in (passed, failed)):
            compared = passed + failed
            executed = compared
        if "success" in record:
            counts.append(record["success"])
    if "execution_success" in observed:
        counts.append(observed["execution_success"])
    if counts or observed:
        if compared is None or not counts:
            return "unknown", "缺少可核验的计划或比较数量"
        if compared == 0:
            return "incomplete", "没有有效比较"
        if any(type(n) is not int or n != executed for n in counts):
            return "incomplete", f"已执行 {executed} 例，与本轮计划或执行数量不符"
    if status in ("running", "queued", "pending") or queue in ("running", "queued", "pending"):
        if record.get("queue_job_id"):
            return "awaiting_receipt", "报告仍记录为执行中，缺少完成回执"
        return "incomplete", "报告仍记录为执行中"
    if compared is not None or status in ("completed", "succeeded") or queue == "completed":
        return "completed", ""
    if record.get("queue_job_id") and status is None and queue is None:
        return "awaiting_receipt", "缺少轮次终态或完成回执"
    return "unknown", "缺少轮次终态或完整比较记录"


def execution_rounds(report):
    rounds = report.get("rounds", {})
    if not isinstance(rounds, dict):
        raise ValueError("rounds 必须是按轮次名称记录的对象")
    entries = [(name, record, False) for name, record in rounds.items()]
    if "focused_recheck" in report:
        entries.append(("focused_recheck", report["focused_recheck"], True))
    result = []
    for name, record, recheck in entries:
        if not isinstance(record, dict):
            raise ValueError(f"轮次 {name} 缺少有效的执行记录")
        job = record.get("queue_job_id")
        if job is not None and not isinstance(job, str):
            raise ValueError(f"轮次 {name} 的作业 ID 格式错误")
        state, reason = _round_completion(record, recheck)
        result.append(dict(name=name, job_id=job, state=state, reason=reason))
    return result


def reconcile_rounds(rounds, receipts):
    by_job = {r["job_id"]: r.get("status") for r in receipts if r.get("job_id")}
    issues = []
    for item in rounds:
        receipt = by_job.get(item["job_id"])
        if receipt == "failed" and item["state"] != "failed":
            item.update(state="failed", reason="本轮关联的 ATK 作业失败")
        elif item["state"] == "completed" and receipt in ("queued", "pending", "running"):
            item.update(state="incomplete", reason=f"本轮关联的 ATK 作业尚未完成（{receipt}）")
        elif item["state"] == "awaiting_receipt":
            if receipt == "completed":
                item.update(state="completed", reason="")
            else:
                item["state"] = "unknown"
        if item["state"] not in ("completed", "not_started"):
            issues.append(f"{item['name']}：{item['reason']}")
    return issues


def formal_job_ids(evidence):
    """An optional explicit selection when a report cites diagnostic jobs as well."""
    formal = evidence.get("formal_job_ids")
    if "formal_job_ids" not in evidence:
        return None
    if (not isinstance(formal, list) or not formal or not all(isinstance(i,str) for i in formal)
            or len(set(formal)) != len(formal) or not set(formal) <= set(evidence.get("job_ids", []))):
        raise ValueError("Invalid evidence.formal_job_ids")
    return formal


from ..hardware.atk_log_summary import focused_receipt, is_focused_job, is_focused_suite


def receipt_can_advance(current, incoming):
    # A later observation may add details at the same stage. Failure wins conflicts.
    rank = {None: 0, "queued": 1, "running": 2, "completed": 3, "failed": 4}
    return rank.get(incoming, 0) >= rank.get(current, 0)


def workspace_job_hint(workspace):
    path = workspace / "02_atk_run/receipts/job-id.txt"
    try:
        if path.resolve() == path and path.is_file():
            job = path.read_text(encoding="utf-8-sig").strip()
            if re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", job):
                return job
    except (OSError, UnicodeError):
        pass
    return None


def workspace_queue_evidence(workspace):
    """Read queue receipts and submission logs from this task's workspace."""
    receipts, locations, submissions = {}, {}, {}

    def read_submission(log):
        if log.is_file() and log.resolve() == log:
            try:
                with log.open("rb") as stream:
                    matches = re.findall(rb"(?m)^Job submitted: ([A-Za-z0-9_-][A-Za-z0-9_.-]*)[ \t]*\r?$", stream.read(65536))
            except OSError:
                return
            for match in matches:
                job = match.decode("ascii")
                submissions[job] = log.relative_to(workspace).as_posix()
                receipts.setdefault(job, {"job_id": job})

    for folder in ("02_atk_run", "02_atk_run/atk_output", "03_report"):
        for log in sorted((workspace / folder).glob("submit*.txt")):
            read_submission(log)

    for folder in ("02_atk_run/receipts", "02_atk_run/receipts/focused", "03_report",
                   "03_report/evidence", "03_report/receipts", "03_report/receipts/focused", "report"):
        directory = workspace / folder
        if directory.resolve() != directory:
            continue
        log = directory / ("submit.txt" if folder == "report" else "submit.log")
        read_submission(log)
        paths = [directory / "job.json"] if folder in ("03_report", "report") else sorted(directory.glob("*.json"))
        for path in paths:
            if not path.is_file() or path.resolve() != path:
                continue
            try:
                raw = json.loads(path.read_bytes())
            except (ValueError, OSError):
                continue
            if not isinstance(raw, dict) or raw.get("status") not in ("running", "completed", "failed", "queued"):
                continue
            job = raw.get("job_id")
            if not isinstance(job, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", job):
                continue
            receipt = receipts.setdefault(job, {"job_id": job})
            if focused_receipt(raw):
                receipt["focused"] = True
            if not receipt_can_advance(receipt.get("status"), raw["status"]):
                continue
            receipt.update({k: raw[k] for k in ("status", "test_suite_json", "result_reason",
                                               "device_id", "started_at", "submitted_at", "finished_at") if k in raw})
            locations[job] = path.relative_to(workspace).as_posix()
    return receipts, locations, submissions


def generation_integrity(result, *, verified_suite_digest=None):
    """Recheck only fixed artifacts inside this platform task's own workspace."""
    validation = result.get('validation', {})
    fields = {'suite_sha256': '01_generate/submission/test_suite.json',
              'atk_input_sha256': '02_atk_run/atk_input/test_suite.atk.json'}
    if not any(validation.get(k) for k in fields):
        return {'status': 'not_recorded', 'verified': False, 'issues': []}
    if not result.get('workspace'):
        return {'status': 'invalid', 'verified': False, 'issues': ['missing_workspace']}
    root = Path(result['workspace']).resolve()
    issues = []
    for key, relative in fields.items():
        expected = validation.get(key)
        if not isinstance(expected, str) or len(expected) != 64:
            issues.append('missing_digest:' + key)
            continue
        file = root / relative
        try:
            if key == "atk_input_sha256" and result.get("verified_input"):
                file = Path(result["verified_input"])
                if file.resolve() != root.parent.parent / "evaluation/executed-suite.json":
                    raise ValueError("Invalid evaluation suite location")
                if verified_suite_digest is not None:
                    if verified_suite_digest != expected:
                        issues.append('digest_mismatch:' + relative)
                    continue
            elif not file.resolve().is_relative_to(root):
                issues.append('outside_workspace:' + relative)
                continue
            digest = hashlib.sha256()
            with file.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    digest.update(chunk)
            if digest.hexdigest() != expected:
                issues.append('digest_mismatch:' + relative)
        except (ValueError, OSError):
            issues.append('missing_or_unreadable:' + relative)
    return {'status': 'verified' if not issues else 'invalid', 'verified': not issues, 'issues': issues}


def task_evidence(task):
    validation = task['result'].get('validation', {})
    completed = (task.get('domain') == 'precision' and task.get('workflow_state') == 'task_succeeded'
                 and task['result'].get('delivery_status') == 'verified')
    return {'version': VERSION, 'generation_passed': validation.get('passed'),
            'generation_integrity': generation_integrity(task['result']),
            'hardware_status': 'workflow_completed' if completed else 'not_evaluated',
            'root_cause_confirmed': None,
            'scope': 'Workflow completion; per-case accuracy is recorded in the ATK results'}
