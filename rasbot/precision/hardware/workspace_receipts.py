"""Read and cancel ATK jobs for one workspace. Also executed on the queue host."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import subprocess
import sys


def scan_workspace(root, workspace, *, active_only=False):
    """Return authoritative records, damaged task receipts and unassigned active files."""
    assigned = Path(workspace).resolve()
    snapshots = assigned / "02_atk_run/atk_input/.rasbot-submissions"
    records, damaged, unassigned = {}, set(), set()
    # A retry can move from running back to jobs between scans.
    states = ("jobs", "running", "jobs")
    if not active_only:
        states += ("completed", "failed")
    for state in states:
        try:
            paths = list((root / state).iterdir())
        except FileNotFoundError:
            # ATK may create state directories lazily. A missing queue is not an empty queue.
            root.stat()
            continue
        for path in paths:
            if path.suffix != ".json":
                continue
            name = path.stem
            try:
                raw = path.read_bytes()
                receipt = json.loads(raw.decode("utf8"))
            except FileNotFoundError:
                continue  # ATK moves files between directories.
            except (OSError, ValueError):
                receipt = None
            owner = receipt.get("workspace") if isinstance(receipt, dict) else None
            try:
                resolved = Path(owner).resolve() if isinstance(owner, str) and owner.strip() else None
            except (ValueError, OSError, RuntimeError):
                resolved = None
            if resolved is None:
                # A job's submission snapshot is created before dispatch. A filename
                # alone never authorizes cancellation of a shared-queue job.
                if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name) and (snapshots / name).is_dir():
                    damaged.add(name)
                elif state in ("jobs", "running"):
                    unassigned.add(name)
                continue
            if resolved != assigned:
                continue
            if (receipt.get("job_id") != name or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name)
                    or (not active_only and receipt.get("status") not in
                        ("pending", "queued", "running", "completed", "failed"))):
                damaged.add(name)
                continue
            records[name] = (path, raw, receipt)
    # A valid record on a later pass supersedes a transient unreadable copy.
    return records, sorted(damaged - records.keys()), sorted(unassigned - records.keys() - damaged)


def workspace_receipts(root, workspace):
    records, damaged, _ = scan_workspace(root, workspace)
    if damaged:
        raise ValueError("本任务的 ATK 回执损坏：" + ", ".join(damaged))
    jobs = {}
    for job, (path, raw, receipt) in records.items():
        # ATK writes local wall-clock timestamps. Resolve offsets on the queue
        # host (including historical DST) before comparing to platform UTC.
        timing = {k: receipt.get(k) for k in ('retry_count', 'failure_origin')}
        for key in ('submitted_at', 'started_at', 'finished_at'):
            try:
                stamp = datetime.fromisoformat(receipt[key].replace('Z', '+00:00'))
                timing[key] = stamp.astimezone(timezone.utc).isoformat()
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError, OSError):
                timing[key] = None
        jobs[job] = dict(job_id=job, status=receipt["status"], receipt=path.as_posix(),
                         timing=timing, raw=raw.decode("utf8"))
    return [jobs[key] for key in sorted(jobs)]


def cancel_workspace(root, workspace):
    records, damaged, unassigned = scan_workspace(root, workspace, active_only=True)
    for name, (_, _, job) in records.items():
        if job.get("terminal_intent") != "cancel" and job.get("lifecycle_state") != "cancel_requested":
            subprocess.run(["atk-queue", "cancel", "--queue-dir", str(root), name],
                           check=True, stdout=sys.stderr)
    return dict(active=sorted(records), damaged_receipts=damaged, unassigned_receipts=unassigned)


if __name__ == "__main__" and len(sys.argv) > 1:
    if sys.argv[1] == "--cancel":
        print(json.dumps(cancel_workspace(Path(".atk_queue"), sys.argv[2])))
    else:
        print(json.dumps(workspace_receipts(Path(".atk_queue"), sys.argv[1])))
