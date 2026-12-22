"""Submit one ATK job using the workspace and route bound to a platform task."""
import argparse
import json
from pathlib import Path
import sqlite3
import sys
import uuid
from contextlib import closing

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from rasbot.precision.execution.inputs import remote_workspace
from rasbot.precision.hardware.atk_queue import Queue, evidence_command
from rasbot.source_package import safe_path


def submit(task_directory, suite, job_id, retries=None):
    if not (safe_path(suite) and suite.startswith("02_atk_run/atk_input/") and suite.lower().endswith(".json")):
        raise ValueError("用例路径必须相对于已分配工作区，形如 02_atk_run/atk_input/test_suite.atk.json")
    directory = Path(task_directory).resolve()
    database = directory.parent.parent / "rasbot.db"
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        row = db.execute("SELECT w.body FROM task_workflows w JOIN tasks t ON t.id=w.task_id "
                         "WHERE t.id=? AND t.domain='precision' AND w.active=1 AND t.state='engine_running'",
                         (directory.name,)).fetchone()
    if not row:
        raise ValueError("精度任务未在执行，无法提交作业")
    run = json.loads(row[0])
    workspace = remote_workspace(run)
    if directory != Path(run["root"]).resolve():
        raise ValueError("找不到本任务绑定的工作区")
    route = run["queue_route"]
    args = [workspace, suite, job_id, route["server"]]
    if retries is not None:
        args.append(str(retries))
    script = Path(__file__).with_name("submit_snapshot.py").read_bytes()
    # Register before the final state check. A stop or validation transition
    # either sees this ticket or prevents dispatch. Never hold SQLite over SSH.
    ticket = directory / (".atk-submit-" + uuid.uuid4().hex)
    ticket.touch(exist_ok=False)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        active = db.execute("SELECT 1 FROM tasks WHERE id=? AND state='engine_running'",
                            (directory.name,)).fetchone()
    if not active:
        ticket.unlink(missing_ok=True)
        raise ValueError("精度任务未在执行，无法提交作业")
    # A lost reply leaves the ticket for remote reconciliation, including after restart.
    reply = Queue(route).execute(evidence_command(*args), script)
    ticket.unlink(missing_ok=True)
    return reply


def submissions_finished(run):
    """Called only after new submissions have been disabled in the task store."""
    tickets = [p for p in Path(run["root"]).iterdir() if p.name.startswith(".atk-submit-")]
    if not tickets:
        return True
    script = Path(__file__).with_name("submit_snapshot.py").read_bytes()
    reply = Queue(run["queue_route"]).execute(evidence_command("--seal", remote_workspace(run)), script)
    if reply.strip() == b"busy":
        return False
    if reply.strip() != b"sealed":
        raise RuntimeError("无法确认远端提交请求已结束")
    for ticket in tickets:
        ticket.unlink(missing_ok=True)
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task_directory")
    parser.add_argument("suite")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--retries", type=int)
    args = parser.parse_args()
    try:
        sys.stdout.buffer.write(submit(args.task_directory, args.suite, args.job_id, args.retries))
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, str(exc) + "\n")
