"""Verify the queue provenance of a dispatched task without reading Harness artifacts."""
import json
import re
from pathlib import Path

from ..hardware.atk_queue import Queue, evidence_command
from ..hardware import workspace_receipts


def unfinished(jobs):
    return any(job.get("status") not in ("completed", "failed") for job in jobs)


def capture(task_id, version, route, workspace, folder):
    if not route or not workspace:
        raise ValueError("缺少派发时绑定的队列或远端工作区")
    source = dict(task_id=task_id, version=version, workspace=workspace,
                  queue={key: route[key] for key in ("root", "queue_role", "server")})
    try:
        raw = Queue(route).execute(evidence_command(workspace),
                                   Path(workspace_receipts.__file__).read_bytes())
        jobs = json.loads(raw)
    except (OSError, EOFError, RuntimeError, ValueError) as exc:
        raise OSError(f"无法读取 ATK 队列回执：{exc}") from exc
    for job in jobs:
        identity = job["job_id"]
        raw = job.pop("raw").encode("utf8")
        receipt = json.loads(raw)
        if (not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", identity)
                or receipt["workspace"] != workspace or receipt["job_id"] != identity
                or receipt["status"] != job["status"]):
            raise ValueError("Native job receipt mismatch")
        (folder / f"receipt-{identity}.json").write_bytes(raw)
    return dict(source, status="verified" if jobs else "not_found", jobs=jobs)
