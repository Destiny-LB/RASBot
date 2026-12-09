"""Dispatch baseline and candidate tasks and commit the domain evaluation outcome."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from rasbot.core import now
from rasbot.precision.benchmark.catalog import SCHEMA as PRECISION_BENCHMARK
from .trials import next_paired_task


def task_evaluations(store, task_id):
    with store.connect() as db:
        row = db.execute("""SELECT r.id, r.body FROM task_workflows AS w
                            JOIN evolution_runs AS r ON r.id = json_extract(w.body, '$.experiment_id')
                            WHERE w.task_id = ? AND json_extract(w.body, '$.evolution_trial') = 1""",
                         (task_id,)).fetchone()
    if row is None:
        return []
    run = json.loads(row['body'])
    return [dict(run_id=row['id'], role=t['role'], evaluation=t['meta_evaluation'], decision=run.get('decision'))
            for t in run['trials'] if t['task_id'] == task_id and t.get('meta_evaluation')]


def history_scorecard(store, run):
    """Publish the committed, scored decision once for subsequent development sessions."""
    decision = run.get("decision") or {}
    if decision.get("schema") != PRECISION_BENCHMARK:
        return None
    directory = store.root / "evolution" / run["id"]
    path = directory / "benchmark-scorecard.json"
    if not path.is_file():
        directory.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=directory) as staging:
            draft = Path(staging) / path.name
            draft.write_text(json.dumps(decision, ensure_ascii=False, indent=2), encoding="utf8")
            draft.chmod(0o444)
            # Publish only a complete file, even when two history readers arrive together.
            try:
                if os.name == "nt":
                    draft.rename(path)
                else:
                    os.link(draft, path)
            except FileExistsError:
                pass
    return str(path)


def launch_trial(evo, run, inputs_for):
    role, slug, request_id = next_paired_task(run)
    inputs = inputs_for(slug, request_id)
    task_id = evo.runtime.create(run["agent_id"], slug, run[role], request_id=request_id,
                                 workflow_model=run["model"], execution_inputs=inputs,
                                 evolution_trial=True, experiment_id=run["id"])
    trial = dict(task_id=task_id, slug=slug, role=role)
    run["trials"].append(trial)
    return trial


def read_retry_event(run, error):
    attempts = run.get("evidence_read_retries", 0) + 1
    run["evidence_read_retries"] = attempts
    if attempts < 3:
        return f"读取证据暂时失败，第 {attempts} 次：{error}"
    return None


def finish(evo, run, *, verify, score, decide):
    for trial in run["trials"]:
        if "verification_error" in trial:
            continue
        try:
            verify(evo, run, trial)
        except (ValueError, KeyError, TypeError, FileNotFoundError, NotADirectoryError) as exc:
            trial["verification_error"] = str(exc)
        except OSError as exc:
            event = read_retry_event(run, exc)
            if event:
                return evo.save(run, event)
            trial["verification_error"] = str(exc)

    # An invalid trial contributes only its identity and the verification reason.
    inputs = []
    for trial in run["trials"]:
        if "verification_error" in trial:
            inputs.append({k: trial[k] for k in ("slug", "role", "task_id", "verification_error")})
        else:
            inputs.append(trial)
    scorecard = score(dict(run, trials=inputs))
    read_error = next((i for i in scorecard["issues"] if i.get("source") == "read"), None)
    if read_error:
        event = read_retry_event(run, read_error["reason"])
        if event:
            return evo.save(run, event)
    decision = decide(scorecard)
    run.update(state=decision["state"], reason=decision["reason"], decision=decision, finished=now())
    return evo.save(run, decision["reason"], adopt=decision["state"] == "promoted")
