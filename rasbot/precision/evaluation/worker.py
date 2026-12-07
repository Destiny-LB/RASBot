"""Run independent Precision evaluations outside the task and scheduler threads."""
from contextlib import closing
import json
import sqlite3
import threading
import time

from rasbot.core import now

_workers = {}
_errors = {}
_lock = threading.Lock()


def evaluation_directory(store, task_id):
    return store.root / "runs" / task_id / "evaluation"


def _work(evo, execution, trial, directory):
    from . import provenance
    from .evidence import evaluate_trial
    # A per-job database prevents two service processes from evaluating the same cell.
    # SQLite releases the reservation if a process exits.
    with closing(sqlite3.connect(directory / "job.db", timeout=0)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS outcome(body TEXT NOT NULL)")
        if db.execute("SELECT 1 FROM outcome").fetchone() or (directory / "cancel").exists():
            return
        started = time.monotonic()
        source = {}
        try:
            source = provenance.verify(trial["task_id"], execution["harness"], execution.get("queue_route"),
                                       execution.get("remote_workspace"))
        except OSError:
            raise  # Roll back so the scheduler can retry the queue read.
        except ValueError as exc:
            source = dict(status="unbound", reason=str(exc))
        try:
            if source["status"] != "verified":
                raise ValueError(source.get("reason") or "指定工作区未找到 ATK 作业回执")
            evidence = dict(task_id=trial["task_id"], slug=trial["slug"])
            jobs = [j["job_id"] for j in source["jobs"] if j["status"] in ("completed", "failed")]
            failed = [j["job_id"] for j in source["jobs"] if j["status"] == "failed"]
            result = evaluate_trial(evo, dict(execution, jobs=jobs, failed_jobs=failed), evidence)
            outcome = dict(state="completed", result=result, trial=evidence)
        except (FileNotFoundError, NotADirectoryError, ValueError) as exc:
            outcome = dict(state="failed", error=f"{type(exc).__name__}: {exc}")
        except OSError:
            raise
        except Exception as exc:
            outcome = dict(state="failed", error=f"{type(exc).__name__}: {exc}")
        outcome.update(provenance=source, finished=now(), seconds=round(time.monotonic()-started, 3))
        db.execute("INSERT INTO outcome VALUES(?)", (json.dumps(outcome),))


def _run(evo, execution, trial, directory):
    try:
        _work(evo, execution, trial, directory)
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc):
            with _lock:
                _errors[directory] = ValueError(f"Cannot persist evaluation outcome: {exc}")
    except Exception as exc:
        with _lock:
            _errors[directory] = exc if isinstance(exc, OSError) else ValueError(str(exc))
    finally:
        with _lock:
            _workers.pop(directory, None)


def poll(evo, execution, trial):
    directory = evaluation_directory(evo.store, trial["task_id"])
    directory.mkdir(parents=True, exist_ok=True)
    with _lock:
        if directory in _errors:
            raise _errors.pop(directory)
        if directory in _workers:
            return None
        with closing(sqlite3.connect(directory / "job.db")) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='outcome'").fetchone():
                row = db.execute("SELECT body FROM outcome").fetchone()
                if row:
                    return json.loads(row[0])
        worker = threading.Thread(target=_run, args=(evo, execution, trial, directory), daemon=True)
        _workers[directory] = worker
        worker.start()
    return None


def stop(evo, trial):
    directory = evaluation_directory(evo.store, trial["task_id"])
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cancel").touch()
    with _lock:
        if directory in _workers:
            return True
    try:
        with closing(sqlite3.connect(directory / "job.db", timeout=0)) as db, db:
            db.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc):
            return True
        raise
    return False
