import hashlib
from pathlib import Path

from rasbot.evolution import evaluation
from .benchmark import scoring
from . import promotion
from .evaluation import evaluation_directory
from .package import protected_digest


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def intervention_reason(task):
    if any(event["kind"] == "panel.user_message" for event in task.get("events", [])):
        return "演进试验存在人工会话干预"
    if task["result"].get("session_user_messages", 0) > 1:
        return "演进试验存在额外的用户消息"
    return ""


def verify_cell(evo, run, t):
    task = evo.store.get(t["task_id"])
    intervention = intervention_reason(task)
    if intervention:
        raise ValueError(intervention)
    if task["version"] != run[t["role"]]:
        raise ValueError("实际执行版本与冻结版本不符")
    ws = Path(task['result']['workspace'])
    hashes = t.get('evidence_hashes')
    if not hashes:
        raise ValueError("缺少运行时证据指纹")
    for name, expected in hashes.items():
        if digest(ws / name) != expected:
            raise ValueError(f"证据指纹不符：{name}")
    shared = evaluation_directory(evo.store, t["task_id"]) / "shared-inputs.sha256"
    if digest(shared) != t["shared_inputs_sha256"]:
        raise ValueError("证据指纹不符：shared-inputs.sha256")
    result = t.get("evaluation_result")
    if not isinstance(result, dict):
        raise ValueError("缺少独立评价结果 evaluation_result")
    for key in ("workspace", "validation", "verified_input", "native_report", "agent_manifest"):
        if not result.get(key):
            raise ValueError(f"独立评价结果缺少 evaluation_result.{key}")
    validation = result["validation"]
    if not isinstance(validation, dict) or validation.get("passed") is not True:
        raise ValueError("独立评价结果缺少成功的 validation")
    for key in ("suite_sha256", "atk_input_sha256"):
        if not validation.get(key):
            raise ValueError(f"独立评价结果缺少 validation.{key}")
    if (Path(result["workspace"]) != ws or result["native_report"] != t["report_path"]
            or result["verified_input"] != t["verified_input"]
            or Path(t["verified_input"]) != shared.parent / "executed-suite.json"):
        raise ValueError("试验与独立评价结果的产物路径不一致")
    manifest = result["agent_manifest"]
    if not isinstance(manifest, dict) or manifest.get("protected") != protected_digest(ws):
        raise ValueError("算子或真机执行器证据在采集后发生变化")
    task['result'].update(result)
    fingerprints = t.get("evaluation_hashes")
    if not isinstance(fingerprints, dict):
        raise ValueError("缺少评价产物指纹 evaluation_hashes")
    required = {"executed-suite.json", "shared-inputs.sha256"}
    required.update(f"receipt-{job}.json" for job in t["jobs"])
    required.update(f"log-{job}.txt" for job in t["suite_jobs"])
    if t.get("reproduction"):
        required.add("reproduction/result.json")
        required.update(path.relative_to(shared.parent).as_posix()
                        for path in (shared.parent / "reproduction").glob("*") if path.is_file())
    missing = required.difference(fingerprints)
    if missing:
        raise ValueError("evaluation_hashes 缺少指纹：" + ", ".join(sorted(missing)))
    for name, expected in fingerprints.items():
        if digest(shared.parent / name) != expected:
            raise ValueError(f"评价产物指纹不符：{name}")
    verdict = evo.runtime.registry.get("precision").evaluate(task)
    if not verdict["passed"]:
        raise ValueError(f"生成证据校验失败：{verdict.get('artifact_integrity', {})}")


def score(run):
    # The first operator supplied the diagnosis used to develop the candidate.
    return scoring.score_pairs(run["trials"], run["slugs"][1:])


def finish(evo, run):
    return evaluation.finish(evo, run, verify=verify_cell, score=score, decide=promotion.decide)
