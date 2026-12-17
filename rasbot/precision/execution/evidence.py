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
            if raw.get("focused") is True:
                receipt["focused"] = True
            if not receipt_can_advance(receipt.get("status"), raw["status"]):
                continue
            receipt.update({k: raw[k] for k in ("status", "test_suite_json", "result_reason",
                                               "device_id", "started_at", "submitted_at", "finished_at") if k in raw})
            locations[job] = path.relative_to(workspace).as_posix()
    return receipts, locations, submissions


def input_integrity(path, expected):
    """Check the execution input only. Intermediate generator files are not execution evidence."""
    try:
        if path.resolve() != path:
            raise ValueError('真机输入路径不符')
        if not isinstance(expected, str) or not re.fullmatch('[0-9a-f]{64}', expected):
            raise ValueError('真机输入摘要无效')
        digest = hashlib.sha256()
        with path.open('rb') as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError('真机输入摘要不一致')
    except (ValueError, OSError) as exc:
        return dict(status='invalid', verified=False, issues=[str(exc)])
    return dict(status='verified', verified=True, issues=[])


def generation_integrity(result, run_root=None):
    expected = result.get('validation', {}).get('atk_input_sha256')
    if not expected:
        return dict(status='not_recorded', verified=False, issues=[])
    if not result.get('workspace'):
        return dict(status='invalid', verified=False, issues=['missing_workspace'])
    workspace = Path(result['workspace']).resolve()
    if run_root is not None and workspace.parent != run_root.resolve() / 'workspace':
        return dict(status='invalid', verified=False, issues=['任务工作区路径不符'])
    path = workspace / '02_atk_run/atk_input/test_suite.atk.json'
    if result.get('verified_input'):
        path = workspace.parent.parent / 'evidence/executed-suite.json'
        if Path(result['verified_input']).resolve() != path:
            return dict(status='invalid', verified=False, issues=['真机输入归档路径不符'])
    return input_integrity(path, expected)


def task_evidence(task):
    validation = task['result'].get('validation', {})
    completed = (task.get('domain') == 'precision' and task.get('workflow_state') == 'task_succeeded'
                 and task['result'].get('delivery_status') == 'verified')
    return {'version': VERSION, 'generation_passed': validation.get('passed'),
            'hardware_status': 'workflow_completed' if completed else 'not_evaluated',
            'root_cause_confirmed': None,
            'scope': 'Workflow completion; per-case accuracy is recorded in the ATK results'}
