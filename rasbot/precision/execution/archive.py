"""Retain task-owned ATK evidence. Delivery and scoring are separate consumers."""
import hashlib
import json
import re
import shlex
import tempfile
from pathlib import Path, PurePosixPath

from rasbot.core import _io_path
from ..hardware import atk_log_summary
from ..hardware.atk_queue import Queue, evidence_command, hardware_ready
from ..package import WORKSPACE_DEFAULTS, protected_digest
from . import native_metrics, provenance, reports, tensor_outputs
from .inputs import remote_workspace


def evidence_directory(store, task_id):
    return store.root / "runs" / task_id / "evidence"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def nonfinite_evidence(trial):
    """A separate, pinned supplement keeps the original blind-review inputs intact."""
    expected = trial["nonfinite_sha256"]
    if not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{64}", expected):
        raise ValueError("补充指标指纹无效")
    folder = Path(trial["verified_input"]).parent
    path = folder / f"nonfinite-{expected}.json"
    if path.resolve() != path:
        raise ValueError("补充指标路径不符")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("补充指标指纹不符")
    data = json.loads(raw)
    manifest = (folder / "manifest.json").read_bytes()
    if (data["task_id"] != trial["task_id"]
            or data["manifest_sha256"] != hashlib.sha256(manifest).hexdigest()
            or json.loads(manifest)["files"] != trial["evaluation_hashes"]
            or not data["jobs"].keys() <= set(trial["jobs"])):
        raise ValueError("补充指标与任务归档不符")
    return data["jobs"]


def input_hashes(root, slug, source_paths):
    """Fingerprint shared files before the engine can write to the execution tree."""
    excluded = set(map(Path, source_paths)) | {Path("tasks", slug, name) for name in WORKSPACE_DEFAULTS}
    root = _io_path(root)
    return {name.as_posix(): digest(p) for p in root.rglob("*") if p.is_file()
            and (name := p.relative_to(root)) not in excluded}


def check_added_sources(execution, registered, fixed, slug):
    """Check source additions without treating workspace output as versioned code."""
    expected = registered | set(map(Path, fixed)) | {Path("tasks", slug, name) for name in WORKSPACE_DEFAULTS}
    roots = {Path(name) for name in ("scripts", "openskill", "docs", "prompts", "tests")}
    roots.update(Path(p.parts[0]) for p in registered if len(p.parts) > 1)
    for path in execution.rglob("*"):
        name = path.relative_to(execution)
        if name in expected or not (path.is_file() or path.is_symlink()):
            continue
        suffix = name.suffix.lower()
        if suffix in (".py", ".pyw", ".sh", ".ps1", ".bat", ".cmd", ".js", ".mjs", ".cjs") or (
                Path(name.parts[0]) in roots and suffix not in (".pyc", ".pyo", ".log", ".tmp")
                and ".pytest_cache" not in name.parts):
            raise ValueError("Unregistered execution source: " + name.as_posix())


def shared_inputs(store, run, slug):
    execution = _io_path(Path(run["execution_directory"]))
    frozen = _io_path(Path(run["fixed_inputs"])) if run.get("fixed_inputs") else None
    if frozen:
        fixed = json.loads((frozen.parent / (slug + ".json")).read_bytes())
    else:
        if "source_hash_error" in run:
            raise ValueError(run["source_hash_error"])
        fixed = run["source_hashes"]
    files = store.versions.load(run["harness"])["execution_files"]
    owned = set(map(Path, store.versions.source_paths(run["harness"])))
    registered = set(map(Path, files))
    for name, content in files.items():
        path = execution / name
        if path.resolve() != path or not path.is_file() or path.read_bytes() != content.encode("utf8"):
            raise ValueError("Versioned execution source changed: " + name)
    for name in owned - registered:
        path = execution / name
        if path.is_file() or path.is_symlink() or path.resolve() != path:
            raise ValueError("Deleted execution source restored: " + name.as_posix())

    # Both arms hash the entire frozen reference. Only unowned paths are copied
    # from it, so an intentional version override is checked against its own source.
    for name, expected in fixed.items():
        if frozen:
            original = frozen / name
            if original.resolve() != original or digest(original) != expected:
                raise ValueError("Frozen reference changed: " + name)
        if Path(name) not in owned:
            path = execution / name
            if path.resolve() != path or digest(path) != expected:
                raise ValueError("Fixed execution source changed: " + name)
    check_added_sources(execution, registered, fixed, slug)
    return json.dumps(fixed, sort_keys=True).encode(), protected_digest((frozen or execution) / "tasks" / slug)


def submission_evidence(queue, workspace, receipt):
    if not receipt.get("submitted_at") or not receipt.get("test_suite_json"):
        return b""
    args = [workspace, receipt["test_suite_json"], receipt["submitted_at"], receipt["job_id"]]
    return queue.execute(evidence_command(*args), Path(atk_log_summary.__file__).read_bytes())


def collect_logs(store, task_id, queue, workspace, jobs, folder):
    """Keep original logs even if the report or submission can no longer be read."""
    def cancelled():
        with store.connect() as db:
            row = db.execute("SELECT state FROM tasks WHERE id=?", (task_id,)).fetchone()
        return not row or row[0] in ("stopping", "cancelled")

    outputs = {}
    script = Path(atk_log_summary.__file__).read_bytes()
    for job in jobs:
        receipt = json.loads((folder / f"receipt-{job}.json").read_bytes())
        index = receipt.get("output_index")
        if type(index) is not int or index < 0:
            continue
        output = f"{workspace}/02_atk_run/atk_output/job-{index}"
        try:
            payload = queue.read_remote(evidence_command("output", workspace, str(index)),
                                        data=script, cancelled=cancelled)
        except (OSError, RuntimeError, EOFError):
            continue
        header, separator, content = payload.partition(b"\n")
        if not separator or not content:
            continue
        markers = json.loads(header)
        (folder / f"log-{job}.txt").write_bytes(content)
        if markers["invalid"] or markers["failed"]:
            (folder / f"markers-{job}.json").write_bytes(header)
        outputs[job] = output + "/atk_output"
    return outputs


def collect_files(store, run, record, artifacts):
    workspace = Path(run["workspace"])
    slug = record["slug"]
    queue = Queue(run["queue_route"])
    ws = run["remote_workspace"]
    ids = run["jobs"]
    outputs = collect_logs(store, record["task_id"], queue, ws, ids, artifacts)
    manifest, reference = shared_inputs(store, run, slug)
    queue_hashes = queue.execute("bash -o pipefail -c " + shlex.quote(
        "find -L atk_queue -type f ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 "
        "| LC_ALL=C sort -z | xargs -0 -r sha256sum"))
    (artifacts / "shared-inputs.sha256").write_bytes(manifest + queue_hashes)
    config_name = "02_atk_run/atk_run_config.json"
    config_path = workspace / config_name
    if config_path.resolve() != config_path:
        raise ValueError("Linked run configuration")
    config_bytes = config_path.read_bytes()
    protected = protected_digest(workspace)
    generated = {"01_generate/interfaces/constraints.md"} - reference.keys()
    if {k: v for k, v in protected.items() if k not in generated} != reference:
        raise ValueError("Operator or runner assets differ from the task reference")
    scatter = slug == reports.SLUG
    bundle = reports.collect(workspace)
    analysis = bundle['analysis']
    raw_report = json.dumps(bundle, ensure_ascii=False).encode()
    (artifacts / reports.ARCHIVE).write_bytes(raw_report)
    # The runner and configuration belong to the workspace, not to one batch.
    inputs = {name: value for name, value in protected.items() if name.startswith("02_atk_run/")}
    inputs[config_name] = hashlib.sha256(config_bytes).hexdigest()
    checks = "".join(f"{value}  {name}\n" for name, value in sorted(inputs.items()))
    suites_by_job = {}
    record["suite_jobs"] = {}
    for job in ids:
        receipt = json.loads((artifacts / f"receipt-{job}.json").read_bytes())
        if not receipt.get("test_suite_json"):
            record.setdefault("unverified_submissions", []).append(job)
            continue
        suite = receipt["test_suite_json"]
        relative = PurePosixPath(suite)
        if (not isinstance(suite,str) or relative.is_absolute() or relative.as_posix() != suite
                or ".." in relative.parts or not relative.parts or any(ord(c) < 32 for c in suite) or "\\" in suite or ":" in suite):
            raise ValueError("Invalid receipt suite path")
        try:
            raw_suite = submission_evidence(queue, ws, receipt)
        except (OSError, RuntimeError, EOFError) as exc:
            record.setdefault("collection_errors", {})[job] = str(exc)
            raw_suite = b""
        if not raw_suite:
            # Never substitute the workspace's latest suite for a previous submission.
            record.setdefault("unverified_submissions", []).append(job)
            continue
        try:
            suites_by_job[job] = json.loads(raw_suite)
        except (ValueError, UnicodeError):
            suites_by_job[job] = None
            (artifacts / f"suite-{job}.json").write_bytes(raw_suite)
        record["suite_jobs"][job] = dict(path=suite, sha256=hashlib.sha256(raw_suite).hexdigest(),
                                         submission_verified=True)
        if job not in outputs:
            record["suite_jobs"][job]["missing_log"] = True
            continue
        if checks:
            queue.execute("cd " + shlex.quote(ws) + " && sha256sum --quiet -c -", checks.encode())
            checks = ""
        output = outputs[job]
        name = f"outputs-{job}.json"
        mode = "log1p" if slug == "ops-math-v910-aclnnLog1p" else "scatter" if scatter else "input"
        summary = queue.execute(evidence_command(output, mode),
                                Path(tensor_outputs.__file__).read_bytes())
        (artifacts / name).write_bytes(summary)
        # Blind review needs the same device-side violation evidence for every operator.
        raw = queue.execute(evidence_command(output), Path(native_metrics.__file__).read_bytes())
        (artifacts / f'metrics-{job}.json').write_bytes(raw)
    (artifacts / "executed-suite.json").write_text(json.dumps(suites_by_job, ensure_ascii=False), encoding="utf8")
    if not bundle["source_sha256"]:
        raise ValueError("缺少原始报告 03_report/analysis.json 或 Markdown、HTML 主报告")
    verdict = analysis.get("verdict") if isinstance(analysis, dict) else None
    status = verdict.get("status") if isinstance(verdict, dict) else None
    record.update(report_status=status.upper() if isinstance(status, str) else "UNKNOWN",
                  report_sha256=hashlib.sha256(raw_report).hexdigest(), jobs=ids)
    record.update(protected=protected, workspace_hashes={config_name: hashlib.sha256(config_bytes).hexdigest()})


class PendingJobs(RuntimeError):
    """The workspace changed between delivery inspection and archival."""

    def __init__(self, message, jobs):
        super().__init__(message)
        self.job_ids = set(jobs)


class HardwareDisconnected(RuntimeError):
    """Retry collection without publishing a partial archive."""


def retain(store, run):
    """Publish files together, with the manifest digest bound to the task result."""
    task_id = run["id"]
    target = evidence_directory(store, task_id)
    record = dict(task_id=task_id, version=run["harness"], slug=run["trials"][0]["slug"])
    if target.parent.resolve() != target.parent or target.exists():
        raise ValueError("任务证据目录已存在或路径不符")
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".capture-") as tmp:
        folder = Path(tmp)
        try:
            ws = remote_workspace(run)
            source = provenance.capture(task_id, run["harness"], run["queue_route"], ws, folder)
            record["provenance"] = source
            jobs = [j["job_id"] for j in source["jobs"]]
            if provenance.unfinished(source["jobs"]):
                raise PendingJobs("等待工作区全部 ATK 作业结束", jobs)
            checked = run.get("checked_delivery")
            if checked and set(jobs) != set(checked["result"]["jobs"]):
                raise PendingJobs("工作区 ATK 作业清单变化，重新检查交付", jobs)
            if source["status"] != "verified":
                raise ValueError("指定工作区未找到 ATK 作业回执")
            collect_files(store, dict(run, jobs=jobs, remote_workspace=ws), record, folder)
            record["status"] = "complete"
        except PendingJobs:
            raise
        except Exception as exc:
            if not hardware_ready(store):
                raise HardwareDisconnected("等待恢复精度测试环境连接") from exc
            record.update(status="partial", reason=f"{type(exc).__name__}: {exc}")
        record["files"] = {p.name: digest(p) for p in folder.iterdir()}
        manifest = folder / "manifest.json"
        manifest.write_text(json.dumps(record, ensure_ascii=False, sort_keys=True, indent=2), encoding="utf8")
        stamp = dict(status=record["status"], sha256=digest(manifest))
        if "reason" in record:
            stamp["reason"] = record["reason"]
        folder.rename(target)
        return stamp


def read_manifest(root, task):
    stamp = task["result"].get("evidence_archive") or {}
    path = root / "evidence" / "manifest.json"
    if not stamp.get("sha256"):
        raise ValueError(stamp.get("reason") or "缺少任务原始证据")
    if path.resolve() != path:
        raise ValueError("任务证据目录路径不符")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != stamp["sha256"]:
        raise ValueError("任务证据清单指纹不符")
    record = json.loads(raw)
    if (record["task_id"], record["slug"], record["version"]) != (task["id"], task["slug"], task["version"]):
        raise ValueError("任务证据与任务、算子或执行版本不符")
    return record
