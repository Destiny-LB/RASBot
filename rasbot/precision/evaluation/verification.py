from pathlib import Path

from ..execution import provenance, reports
from ..execution.archive import digest, evidence_directory, nonfinite_evidence, read_manifest
from ..package import protected_digest


def bind_archive(folder, workspace, record, trial):
    """Build evaluation-only fields from task-owned evidence."""
    executed = folder / "executed-suite.json"
    files = record["files"]
    report = folder / reports.ARCHIVE
    if files.get(reports.ARCHIVE) != record["report_sha256"] or not record["report_sha256"]:
        raise ValueError("缺少报告归档或报告指纹不符")
    trial.update(report_path=str(report), report_status=record["report_status"],
                 report_sha256=record["report_sha256"], jobs=record["jobs"],
                 suite_jobs=record["suite_jobs"], verified_input=str(executed),
                 evaluation_hashes=files, evidence_hashes=record["workspace_hashes"],
                 shared_inputs_sha256=files["shared-inputs.sha256"])
    return dict(workspace=str(workspace), verified_input=str(executed), native_report=str(report),
                agent_manifest={"protected": record["protected"]},
                validation=dict(passed=True, atk_input_sha256=files["executed-suite.json"]))


def load_cell(store, trial, task):
    folder = evidence_directory(store, trial["task_id"])
    if task["id"] != trial["task_id"] or task["slug"] != trial["slug"]:
        raise ValueError("对照任务与算子不符")
    record = read_manifest(folder.parent, task)
    source = record.get("provenance", {})
    trial["provenance"] = source
    if record["status"] != "complete":
        raise ValueError(record.get("reason") or "任务原始证据不完整")
    if (source.get("status") != "verified" or source["task_id"] != task["id"]
            or source["version"] != task["version"]):
        raise ValueError("作业来源与任务不符")
    if provenance.unfinished(source["jobs"]):
        raise ValueError("任务归档包含未结束的 ATK 作业")
    archived = {job["job_id"] for job in source["jobs"]}
    if set(task["result"].get("jobs", [])) - archived or set(record["jobs"]) != archived:
        raise ValueError("任务归档与交付检查的 ATK 作业清单不符")
    workspace = Path(task["result"]["workspace"])
    if workspace.parent != folder.parent / "workspace" or workspace.resolve() != workspace:
        raise ValueError("任务工作区路径不符")
    result = bind_archive(folder, workspace, record, trial)
    stamp = task["result"]["evidence_archive"]
    trial.pop("nonfinite_sha256", None)
    if "nonfinite_sha256" in stamp:
        trial["nonfinite_sha256"] = stamp["nonfinite_sha256"]
        nonfinite_evidence(trial)
    return result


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
    verify_evidence(evo.store, task, t)


def verify_evidence(store, task, t):
    """Verify task-owned files independently of a particular evolution round."""
    ws = Path(task['result']['workspace'])
    hashes = t.get('evidence_hashes')
    if not hashes:
        raise ValueError("缺少运行时证据指纹")
    for name, expected in hashes.items():
        if digest(ws / name) != expected:
            raise ValueError(f"证据指纹不符：{name}")
    shared = evidence_directory(store, t["task_id"]) / "shared-inputs.sha256"
    if Path(t["report_path"]) != shared.parent / reports.ARCHIVE:
        raise ValueError("报告取证路径不符")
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
    if not validation.get("atk_input_sha256"):
        raise ValueError("证据核验结果缺少 validation.atk_input_sha256")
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
    required = {"executed-suite.json", "shared-inputs.sha256", reports.ARCHIVE}
    required.update(f"receipt-{job}.json" for job in t["jobs"])
    required.update(f"log-{job}.txt" for job, info in t["suite_jobs"].items() if not info.get("missing_log"))
    missing = required.difference(fingerprints)
    if missing:
        raise ValueError("evaluation_hashes 缺少指纹：" + ", ".join(sorted(missing)))
    if t["report_sha256"] != fingerprints[reports.ARCHIVE]:
        raise ValueError("报告归档指纹不符")
    for name, expected in fingerprints.items():
        if Path(name).name != name or (shared.parent / name).resolve() != shared.parent / name:
            raise ValueError(f"任务证据路径不符：{name}")
        actual = shared_digest if name == shared.name else digest(shared.parent / name)
        if actual != expected:
            raise ValueError(f"评价产物指纹不符：{name}")
    if validation["atk_input_sha256"] != fingerprints["executed-suite.json"]:
        raise ValueError("真机提交输入指纹不符")
    stamp = task["result"].get("evidence_archive") or {}
    if "nonfinite_sha256" in stamp or "nonfinite_sha256" in t:
        if not stamp.get("nonfinite_sha256") or stamp["nonfinite_sha256"] != t.get("nonfinite_sha256"):
            raise ValueError("补充指标与任务指纹不符")
        read_manifest(shared.parent.parent, task)
        nonfinite_evidence(t)
