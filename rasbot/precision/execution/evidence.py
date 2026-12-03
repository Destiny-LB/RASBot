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


def formal_job_ids(evidence):
    """An optional explicit selection when a report cites diagnostic jobs as well."""
    formal = evidence.get("formal_job_ids")
    if "formal_job_ids" not in evidence:
        return None
    if (not isinstance(formal, list) or not formal or not all(isinstance(i,str) for i in formal)
            or len(set(formal)) != len(formal) or not set(formal) <= set(evidence.get("job_ids", []))):
        raise ValueError("Invalid evidence.formal_job_ids")
    return formal


def focused_receipt(receipt):
    return receipt.get("focused") is True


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


def generation_integrity(result):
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
