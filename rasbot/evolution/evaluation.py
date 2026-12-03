"""Dispatch paired tasks and commit the domain evaluation outcome."""
from rasbot.core import now
from .trials import next_paired_task


def launch_trial(evo, run, inputs_for):
    role, slug, request_id = next_paired_task(run)
    inputs = inputs_for(slug, request_id)
    task_id = evo.runtime.create(run["agent_id"], slug, run[role], request_id=request_id,
                                 workflow_model=run["model"], execution_inputs=inputs,
                                 evolution_trial=True, experiment_id=run["id"])
    trial = dict(task_id=task_id, slug=slug, role=role)
    run["trials"].append(trial)
    return trial


def evidence_failure(evo, run, trial, error):
    detail = {key: trial.get(key) for key in ("slug", "role", "task_id")}
    reason = f"{detail['slug']} / {detail['role']}：{error}"
    run.update(state="inconclusive", reason=reason, finished=now(),
               decision=dict(state="inconclusive", reason=reason, evidence_failure=detail))
    return evo.save(run, reason)


def retry_read(evo, run, trial, error):
    attempts = run.get("evidence_read_retries", 0) + 1
    run["evidence_read_retries"] = attempts
    if attempts >= 3:
        return evidence_failure(evo, run, trial, error)
    return evo.save(run, f"读取证据暂时失败，第 {attempts} 次：{error}")


def finish(evo, run, *, verify, score, decide):
    for trial in run["trials"]:
        try:
            verify(evo, run, trial)
            if not trial.get("comparable"):
                raise ValueError("缺少可信的端到端证据")
        except (ValueError, KeyError, TypeError, FileNotFoundError, NotADirectoryError) as exc:
            return evidence_failure(evo, run, trial, exc)
        except OSError as exc:
            return retry_read(evo, run, trial, exc)
    try:
        scorecard = score(run)
        decision = decide(scorecard)
    except OSError as exc:
        return retry_read(evo, run, {"slug": "benchmark", "role": "evaluator"}, exc)
    run.update(state=decision["state"], reason=decision["reason"], decision=decision, finished=now())
    return evo.save(run, decision["reason"], adopt=decision["state"] == "promoted")
