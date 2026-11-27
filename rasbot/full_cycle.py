import hashlib
from pathlib import Path

from . import precision_bench
from .core import now
from .meta_evaluation import evaluate


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def has_manual_input(task):
    return any(event["kind"] == "panel.user_message" for event in task.get("events", []))


def verify_cell(evo, run, t):
    task = evo.store.get(t["task_id"])
    if has_manual_input(task):
        raise ValueError("演进试验存在人工会话干预")
    if task["version"] != run[t["role"]]:
        raise ValueError("实际执行版本与冻结版本不符")
    ws = Path(task['result']['workspace'])
    hashes = t.get('evidence_hashes')
    if not hashes:
        raise ValueError("缺少运行时证据指纹")
    for name, expected in hashes.items():
        if digest(ws / name) != expected:
            raise ValueError(f"证据指纹不符：{name}")
    shared = evo.store.root / "runs" / t["task_id"] / "shared-inputs.sha256"
    if digest(shared) != t["shared_inputs_sha256"]:
        raise ValueError("证据指纹不符：shared-inputs.sha256")
    verdict = evo.runtime.registry.get("precision").evaluate(task)
    if not verdict["passed"]:
        raise ValueError(f"生成证据校验失败：{verdict.get('artifact_integrity', {})}")
    t["meta_evaluation"] = evaluate(task, evo.runtime.repo, evo.store.root / "tool-deps")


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


def finish(evo, run):
    for trial in run["trials"]:
        try:
            verify_cell(evo, run, trial)
        except (ValueError, KeyError, TypeError, FileNotFoundError, NotADirectoryError) as exc:
            return evidence_failure(evo, run, trial, exc)
        except OSError as exc:
            return retry_read(evo, run, trial, exc)
    for t in run["trials"]:
        measured = t["meta_evaluation"]
        if not t.get("comparable") or measured["validity"]["eligible"] is not True:
            run.update(state="inconclusive", reason="缺少可信的端到端证据")
            return evo.save(run, run["reason"])
        metrics = measured["quality"]["metrics"]
        if t["role"] == "candidate" and any(metrics.get(k) is None for k in ("valid_rules", "deliverables")):
            run.update(state="inconclusive", reason="候选生成产物缺少测量结果")
            return evo.save(run, run["reason"])
        if t["role"] == "candidate" and (metrics["valid_rules"] < 1 or metrics["deliverables"] < 1):
            run.update(state="rejected", reason="候选生成产物未通过验收")
            return evo.save(run, run["reason"])
    try:
        decision = precision_bench.decide(run["trials"], run["slugs"])
    except OSError as exc:
        return retry_read(evo, run, {"slug":"benchmark","role":"evaluator"}, exc)
    run.update(state=decision["state"], decision=decision, finished=now())
    return evo.save(run, decision["reason"], adopt=decision["state"] == "promoted")
