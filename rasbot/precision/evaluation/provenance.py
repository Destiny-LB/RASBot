"""Verify the queue provenance of a dispatched task without reading Harness artifacts."""
import json
from pathlib import Path
import shlex

from ..hardware.atk_queue import Queue
from ..hardware import workspace_receipts


def verify(task_id, version, route, workspace):
    if not route or not workspace:
        raise ValueError("缺少派发时绑定的队列或远端工作区")
    source = dict(task_id=task_id, version=version, workspace=workspace,
                  queue={key: route[key] for key in ("root", "queue_role", "server")})
    try:
        raw = Queue(route).execute("python3 - " + shlex.quote(workspace),
                                   Path(workspace_receipts.__file__).read_bytes())
        jobs = json.loads(raw)
    except (OSError, EOFError, RuntimeError, ValueError) as exc:
        raise OSError(f"无法读取 ATK 队列回执：{exc}") from exc
    return dict(source, status="verified" if jobs else "not_found", jobs=jobs)
