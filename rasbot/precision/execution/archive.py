"""Retain task-owned ATK evidence. Delivery and scoring are separate consumers."""
import hashlib
import json
import shlex
import tempfile
from pathlib import Path, PurePosixPath

from rasbot.core import _io_path
from ..hardware import atk_log_summary
from ..hardware.atk_queue import Queue, evidence_command
from ..package import WORKSPACE_DEFAULTS, editable, protected_digest, snapshot
from . import native_metrics, provenance, reports, tensor_outputs
from .inputs import remote_workspace


def evidence_directory(store, task_id):
    return store.root / "runs" / task_id / "evidence"


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def input_hashes(root, slug):
    """Fingerprint shared files before the engine can write to the execution tree."""
    defaults = {f"tasks/{slug}/{name}" for name in WORKSPACE_DEFAULTS}
    root = _io_path(root)
    return {name: digest(p) for p in root.rglob("*") if p.is_file()
            and (name := p.relative_to(root).as_posix()) not in defaults and not editable(name)}


def shared_inputs(store, run, slug):
    execution = _io_path(Path(run["execution_directory"]))
    frozen = _io_path(Path(run["fixed_inputs"])) if run.get("fixed_inputs") else None
    if frozen:
        fixed = json.loads((frozen.parent / (slug + ".json")).read_bytes())
    else:
        if "source_hash_error" in run:
            raise ValueError(run["source_hash_error"])
        fixed = run["source_hashes"]
    for name, expected in fixed.items():
        path = execution / name
        if (path.resolve() != path or digest(path) != expected
                or (frozen and digest(frozen / name) != expected)):
            raise ValueError("Fixed execution source changed: " + name)
    with store.connect() as conn:
        row = conn.execute("SELECT body FROM versions WHERE id=?", (run["harness"],)).fetchone()
    if snapshot(execution) != json.loads(row[0])["execution_files"]:
        raise ValueError("Versioned execution files changed during task")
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
    (artifacts / (reports.ARCHIVE if scatter else reports.BUNDLE)).write_bytes(raw_report)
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
            if source["status"] != "verified":
                raise ValueError("指定工作区未找到 ATK 作业回执")
            jobs = [j["job_id"] for j in source["jobs"] if j["status"] in ("completed", "failed")]
            collect_files(store, dict(run, jobs=jobs, remote_workspace=ws), record, folder)
            record["status"] = "complete"
        except Exception as exc:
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
