import hashlib
from pathlib import Path

from ..benchmark import report_claims
from .worker import evaluation_directory
from ..execution.evidence import generation_integrity
from ..package import protected_digest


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
    scatter = t.get("slug") == report_claims.SLUG
    if scatter:
        if Path(t["report_path"]) != shared.parent / report_claims.ARCHIVE:
            raise ValueError("ScatterAdd 报告取证路径不符")
    elif Path(t["report_path"]).relative_to(ws).as_posix() not in hashes:
        raise ValueError("缺少原始报告指纹")
    shared_digest = digest(shared)
    if shared_digest != t["shared_inputs_sha256"]:
        raise ValueError("证据指纹不符：shared-inputs.sha256")
    result = t.get("evaluation_result")
    if not isinstance(result, dict):
        raise ValueError("缺少证据核验结果 evaluation_result")
    for key in ("workspace", "validation", "verified_input", "native_report", "agent_manifest"):
        if not result.get(key):
            raise ValueError(f"证据核验结果缺少 evaluation_result.{key}")
    validation = result["validation"]
    if not isinstance(validation, dict) or validation.get("passed") is not True:
        raise ValueError("证据核验结果缺少成功的 validation")
    for key in ("suite_sha256", "atk_input_sha256"):
        if not validation.get(key):
            raise ValueError(f"证据核验结果缺少 validation.{key}")
    if (Path(result["workspace"]) != ws or result["native_report"] != t["report_path"]
            or result["verified_input"] != t["verified_input"]
            or Path(t["verified_input"]) != shared.parent / "executed-suite.json"):
        raise ValueError("试验与证据核验结果的产物路径不一致")
    manifest = result["agent_manifest"]
    if not isinstance(manifest, dict) or manifest.get("protected") != protected_digest(ws):
        raise ValueError("算子或真机执行器证据在采集后发生变化")
    fingerprints = t.get("evaluation_hashes")
    if not isinstance(fingerprints, dict):
        raise ValueError("缺少评价产物指纹 evaluation_hashes")
    required = {"executed-suite.json", "shared-inputs.sha256"}
    if scatter:
        required.add(report_claims.ARCHIVE)
    required.update(f"receipt-{job}.json" for job in t["jobs"])
    required.update(f"log-{job}.txt" for job in t["suite_jobs"])
    missing = required.difference(fingerprints)
    if missing:
        raise ValueError("evaluation_hashes 缺少指纹：" + ", ".join(sorted(missing)))
    for name, expected in fingerprints.items():
        actual = shared_digest if name == shared.name else digest(shared.parent / name)
        if actual != expected:
            raise ValueError(f"评价产物指纹不符：{name}")
    # The archive loop already checked the bytes of the executed suite.
    integrity = generation_integrity(result, verified_suite_digest=fingerprints["executed-suite.json"])
    if not integrity["verified"]:
        raise ValueError(f"生成证据校验失败：{integrity}")
