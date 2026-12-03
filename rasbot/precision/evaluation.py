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
    from .benchmark.evidence import evaluate_trial
    # A per-job database prevents two service processes from evaluating the same cell.
    # SQLite releases the reservation if a process exits; the replay job ID is stable.
    with closing(sqlite3.connect(directory / "job.db", timeout=0)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS outcome(body TEXT NOT NULL)")
        if db.execute("SELECT 1 FROM outcome").fetchone() or (directory / "cancel").exists():
            return
        started = time.monotonic()
        try:
            evidence = dict(task_id=trial["task_id"], slug=trial["slug"])
            result = evaluate_trial(evo, execution, evidence)
            outcome = dict(state="completed", result=result, trial=evidence)
        except Exception as exc:
            outcome = dict(state="failed", error=f"{type(exc).__name__}: {exc}")
        outcome.update(finished=now(), seconds=round(time.monotonic()-started, 3))
        db.execute("INSERT INTO outcome VALUES(?)", (json.dumps(outcome),))


def _run(evo, execution, trial, directory):
    try:
        _work(evo, execution, trial, directory)
    except sqlite3.OperationalError as exc:
        if "locked" not in str(exc):
            with _lock:
                _errors[directory] = str(exc)
    except Exception as exc:
        with _lock:
            _errors[directory] = str(exc)
    finally:
        with _lock:
            _workers.pop(directory, None)


def poll(evo, execution, trial):
    directory = evaluation_directory(evo.store, trial["task_id"])
    directory.mkdir(parents=True, exist_ok=True)
    with _lock:
        if directory in _errors:
            raise ValueError("Cannot persist evaluation outcome: " + _errors.pop(directory))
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
    from .hardware.atk_queue import Queue, QUEUE_PATH
    directory = evaluation_directory(evo.store, trial["task_id"])
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "cancel").touch()
    intent = directory / "replay-route.json"
    active = False
    if intent.exists():
        job = "rasbot-replay-" + trial["task_id"]
        command = (f'if test -f .atk_queue/jobs/{job}.json || test -f .atk_queue/running/{job}.json; '
                   f'then {QUEUE_PATH} atk-queue cancel --queue-dir .atk_queue {job} >&2 && echo active; fi')
        active = bool(Queue(json.loads(intent.read_bytes())).execute(command).strip())
    with _lock:
        if active or directory in _workers:
            return True
    try:
        with closing(sqlite3.connect(directory / "job.db", timeout=0)) as db, db:
            db.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc):
            return True
        raise
    return False
