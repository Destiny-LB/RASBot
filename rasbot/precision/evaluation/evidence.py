"""Collect Harness-specific benchmark inputs after queue provenance is established."""
import hashlib
import json
import re
import shlex
from pathlib import Path, PurePosixPath

from ..benchmark import report_claims
from ..hardware.atk_queue import Queue
from . import submitted_input
from .worker import evaluation_directory


def submission_evidence(queue, workspace, receipt, mode):
    if not receipt.get("submitted_at") or not receipt.get("test_suite_json"):
        return b""
    args = [workspace, receipt["test_suite_json"], receipt["submitted_at"], mode]
    return queue.execute("python3 -I - " + shlex.join(args), Path(submitted_input.__file__).read_bytes())


def evaluate_trial(driver, run, t):
    from rasbot.core import _io_path
    from ..package import protected_digest, snapshot
    workspace = Path(run["workspace"])
    execution = _io_path(Path(run["execution_directory"]))
    frozen = _io_path(Path(run["fixed_inputs"]))
    manifest = frozen.parent / (t["slug"] + ".json")
    fixed = json.loads(manifest.read_bytes())
    for name, expected in fixed.items():
        path = execution / name
        if (path.resolve() != path or hashlib.sha256(path.read_bytes()).hexdigest() != expected
                or hashlib.sha256((frozen / name).read_bytes()).hexdigest() != expected):
            raise ValueError("Fixed execution source changed: " + name)
    with driver.store.connect() as conn:
        row = conn.execute("SELECT body FROM versions WHERE id=?", (run["harness"],)).fetchone()
    if snapshot(execution) != json.loads(row[0])["execution_files"]:
        raise ValueError("Versioned execution files changed during trial")
    artifacts = evaluation_directory(driver.store, t["task_id"])
    artifacts.mkdir(parents=True, exist_ok=True)
    queue = Queue(run["queue_route"])
    cancelled = (artifacts / "cancel").exists
    ws = run["remote_workspace"]
    queue_hashes = queue.execute("bash -o pipefail -c " + shlex.quote(
        "find -L atk_queue -type f ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 "
        "| LC_ALL=C sort -z | xargs -0 -r sha256sum"))
    (artifacts / "shared-inputs.sha256").write_bytes(manifest.read_bytes() + queue_hashes)
    config_name = "02_atk_run/atk_run_config.json"
    config_path = workspace / config_name
    if config_path.resolve() != config_path:
        raise ValueError("Linked run configuration")
    config_bytes = config_path.read_bytes()
    protected = protected_digest(workspace)
    reference = protected_digest(frozen / "tasks" / t["slug"])
    generated = {"01_generate/interfaces/constraints.md"} - reference.keys()
    if {k: v for k, v in protected.items() if k not in generated} != reference:
        raise ValueError("Operator or runner assets differ from the task reference")
    scatter = t['slug'] == report_claims.SLUG
    if scatter:
        bundle = report_claims.collect(workspace)
        analysis = bundle['analysis']
        raw_report = json.dumps(bundle, ensure_ascii=False).encode()
        report = artifacts / report_claims.ARCHIVE
        report.write_bytes(raw_report)
    else:
        report = workspace / "03_report/analysis.json"
        if report.resolve() != report:
            raise ValueError("Linked analysis report")
        raw_report = report.read_bytes()
        try:
            analysis = json.loads(raw_report)
        except (ValueError, UnicodeError):
            analysis = {}
    links = analysis.get("evidence") if isinstance(analysis, dict) else None
    links = links if isinstance(links, dict) else {}
    ids = links.get("job_ids") or run.get("jobs", [])
    if not isinstance(ids, list) or not ids or not all(
        isinstance(j, str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", j) for j in ids
    ):
        raise ValueError("Missing or invalid queue job IDs")
    if not set(ids) <= set(run["jobs"]):
        raise ValueError("报告引用了未归属本次任务的作业")
    ids = list(dict.fromkeys([*ids, *run.get("failed_jobs", [])]))
    tensor_files = []
    malformed_suites = []
    suites_by_job = {}
    completed = {}
    bound_failed_inputs = False
    t["suite_jobs"] = {}
    for job in dict.fromkeys(ids):
        filename = shlex.quote(job + ".json")
        raw_receipt = queue.read_remote(
            f"if test -f .atk_queue/completed/{filename}; then cat .atk_queue/completed/{filename}; "
            f"elif test -f .atk_queue/failed/{filename}; then cat .atk_queue/failed/{filename}; fi",
            cancelled=cancelled, require_output=True)
        receipt = json.loads(raw_receipt)
        if receipt["job_id"] != job or receipt["workspace"] != ws:
            raise ValueError("Native job receipt mismatch")
        (artifacts / ("receipt-" + job + ".json")).write_bytes(raw_receipt)
        failed = receipt["status"] == "failed"
        if not failed and (receipt["status"] != "completed" or receipt["result_exit_code"] != 0):
            raise ValueError("ATK job did not complete successfully")
        if failed and (receipt.get("focused") or not receipt.get("test_suite_json")):
            continue
        inputs = {name: value for name, value in protected.items() if name.startswith("02_atk_run/")}
        suite = receipt["test_suite_json"]
        relative = PurePosixPath(suite)
        if (not isinstance(suite,str) or relative.is_absolute() or relative.as_posix() != suite
                or ".." in relative.parts or not relative.parts or any(ord(c) < 32 for c in suite) or "\\" in suite or ":" in suite):
            raise ValueError("Invalid receipt suite path")
        suite_file = workspace / suite
        if suite_file.resolve() != suite_file:
            raise ValueError("Linked suite path")
        if failed:
            raw_suite = submission_evidence(queue, ws, receipt, "content")
            if not raw_suite:
                continue
            bound_failed_inputs = True
        else:
            completed[job] = receipt
            raw_suite = (suite_file.read_bytes() if suite_file.is_file() else
                         queue.read_remote("cat -- " + shlex.quote(ws + "/" + suite), cancelled=cancelled))
        try:
            suites_by_job[job] = json.loads(raw_suite)
        except (ValueError, UnicodeError):
            malformed_suites.append(job)
            suites_by_job[job] = None
            (artifacts / f"suite-{job}.json").write_bytes(raw_suite)
        inputs[config_name] = hashlib.sha256(config_bytes).hexdigest()
        inputs[suite] = hashlib.sha256(raw_suite).hexdigest()
        t["suite_jobs"][job] = dict(path=suite, sha256=inputs[suite])
        if failed:
            t["suite_jobs"][job]["submission_verified"] = True
        checks = "".join(f"{value}  {name}\n" for name, value in sorted(inputs.items()))
        if not failed:
            queue.execute("cd " + shlex.quote(ws) + " && sha256sum --quiet -c -", checks.encode())
        if failed and type(receipt.get("output_index")) is not int:
            (artifacts / f"log-{job}.txt").write_bytes(b"")
            continue
        output = ws + "/02_atk_run/atk_output/job-" + str(int(receipt["output_index"]))
        source = shlex.quote(output)
        if run.get("collect_tensors"):
            from . import tensor_outputs
            name = f"outputs-{job}.json"
            mode = " log1p" if t["slug"] == "ops-math-v910-aclnnLog1p" else " scatter" if scatter else ""
            summary = queue.execute("python3 -I - " + shlex.quote(output + "/atk_output") + mode,
                                    Path(tensor_outputs.__file__).read_bytes())
            (artifacts / name).write_bytes(summary)
            tensor_files.append(name)
        if scatter:
            from . import native_metrics
            name = f'metrics-{job}.json'
            raw = queue.execute('python3 -I - ' + shlex.quote(output + '/atk_output'),
                                Path(native_metrics.__file__).read_bytes())
            (artifacts / name).write_bytes(raw)
            tensor_files.append(name)
        raw_log = queue.read_remote(
            f"if test -d {source}; then find -L {source} -name atk.log -exec cat {{}} ';'; fi",
            cancelled=cancelled,
        )
        (artifacts / ("log-" + job + ".txt")).write_bytes(raw_log)
    if bound_failed_inputs:
        for job, receipt in completed.items():
            record = t["suite_jobs"][job]
            digest = submission_evidence(queue, ws, receipt, "digest")
            record["submission_verified"] = digest == record["sha256"].encode()
    verdict = analysis.get("verdict") if isinstance(analysis, dict) else None
    status = verdict.get("status") if isinstance(verdict, dict) else None
    t.update(
        report_path=str(report),
        report_status=status.upper() if isinstance(status, str) else "UNKNOWN",
        report_sha256=hashlib.sha256(raw_report).hexdigest(),
        jobs=ids,
    )
    suite = workspace / "01_generate/submission/test_suite.json"
    if suite.resolve() != suite:
        raise ValueError("Linked submitted suite")
    raw_rules = suite.read_bytes()
    atk = artifacts / "executed-suite.json"
    atk.write_text(json.dumps(suites_by_job, ensure_ascii=False), encoding="utf8")
    t["verified_input"] = str(atk)
    result = dict(
        workspace=str(workspace),
        verified_input=str(atk),
        validation=dict(
            passed=True,
            suite_sha256=hashlib.sha256(raw_rules).hexdigest(),
            atk_input_sha256=hashlib.sha256(atk.read_bytes()).hexdigest(),
        ),
        agent_manifest={"protected": protected},
        native_report=t["report_path"],
    )
    t["evidence_hashes"] = {
        config_name: hashlib.sha256(config_bytes).hexdigest(),
    }
    names = ["shared-inputs.sha256", "executed-suite.json"]
    if scatter:
        names.append(report_claims.ARCHIVE)
    else:
        t["evidence_hashes"]["03_report/analysis.json"] = t["report_sha256"]
    names.extend(f"receipt-{job}.json" for job in ids)
    names.extend(tensor_files)
    names.extend(f"suite-{job}.json" for job in malformed_suites)
    names.extend(f"log-{job}.txt" for job in t["suite_jobs"])
    t["evaluation_hashes"] = {name: hashlib.sha256((artifacts / name).read_bytes()).hexdigest() for name in names}
    return result
