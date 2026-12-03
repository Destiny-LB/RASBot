"""Verify the report against the task's actual ATK jobs and executed inputs."""
import hashlib
import io
import json
import re
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath

from ..hardware.atk_queue import Queue
from ..evaluation import evaluation_directory
from ..execution.evidence import focused_receipt, formal_job_ids


def resolve_observations(observations):
    compared = {}
    conflicts = []
    for case, samples in sorted(observations.items()):
        values = {entry["passed"] for entry in samples}
        if len(values) == 1:
            compared[case] = values.pop()
        else:
            jobs = sorted({entry["job"] for entry in samples})
            conflicts.append(f"case {case} ({', '.join(jobs)})")
    if conflicts:
        raise ValueError("Conflicting ATK observations: " + ", ".join(conflicts))
    return compared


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
    verification = subprocess.run(
        [
            sys.executable,
            str(frozen / "scripts/verify_precision_report.py"),
            "--task-dir",
            str(workspace),
        ],
        capture_output=True,
        timeout=60,
    )
    if verification.returncode:
        raise ValueError("Native report validation failed: " + (verification.stdout + verification.stderr).decode("utf8", errors="replace")[-2500:])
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
    report = workspace / "03_report/analysis.json"
    analysis = json.loads(report.read_bytes())
    if analysis["task"]["slug"] != t["slug"]:
        raise ValueError("Incorrect native report operator")
    if analysis["verdict"]["status"].lower() == "blocked":
        raise ValueError("Harness reported blocked: " + str(analysis["verdict"].get("summary") or "精度比较受阻"))
    ids = analysis["evidence"]["job_ids"]
    if not ids or not all(
        isinstance(j, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", j) for j in ids
    ):
        raise ValueError("Missing native queue job IDs")
    observations = {}
    source_receipts = {}
    executed_rows = {}
    t["suite_jobs"] = {}
    formal = formal_job_ids(analysis["evidence"])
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
        suite = receipt["test_suite_json"]
        if formal is not None and job in formal and receipt.get("focused"):
            raise ValueError("Diagnostic queue receipt declared as formal")
        diagnostic = job not in formal if formal is not None else focused_receipt(receipt)
        if diagnostic:
            continue
        if receipt["status"] == "failed":
            # Retain the attempt; only completed jobs can substantiate case comparisons.
            continue
        if receipt["status"] != "completed" or receipt["result_exit_code"] != 0:
            raise ValueError("Formal ATK job did not complete successfully")
        inputs = {name: value for name, value in protected.items() if name.startswith("02_atk_run/")}
        relative = PurePosixPath(suite)
        if (not isinstance(suite,str) or relative.is_absolute() or relative.as_posix() != suite
                or ".." in relative.parts or not relative.parts or any(ord(c) < 32 for c in suite) or "\\" in suite or ":" in suite):
            raise ValueError("Invalid receipt suite path")
        suite_file = workspace / suite
        if suite_file.resolve() != suite_file:
            raise ValueError("Linked suite path")
        raw_suite = (suite_file.read_bytes() if suite_file.is_file() else
                     queue.read_remote("cat -- " + shlex.quote(ws + "/" + suite), cancelled=cancelled))
        batch = {}
        for item in json.loads(raw_suite):
            case = item["id"]
            if type(case) is not int or case in batch or (case in executed_rows and executed_rows[case] != item):
                raise ValueError("Duplicate or conflicting case specification")
            batch[case] = item
        if not batch:
            raise ValueError("Empty formal suite")
        inputs[config_name] = hashlib.sha256(config_bytes).hexdigest()
        inputs[suite] = hashlib.sha256(raw_suite).hexdigest()
        t["suite_jobs"][job] = dict(path=suite, sha256=inputs[suite], cases=sorted(batch))
        executed_rows.update(batch)
        checks = "".join(f"{value}  {name}\n" for name, value in sorted(inputs.items()))
        queue.execute("cd " + shlex.quote(ws) + " && sha256sum --quiet -c -", checks.encode())
        output = ws + "/02_atk_run/atk_output/job-" + str(int(receipt["output_index"]))
        log = queue.read_remote(
            "find -L " + shlex.quote(output) + " -name atk.log -exec cat {} " + shlex.quote(";"), cancelled=cancelled
        ).decode(errors="replace")
        (artifacts / ("log-" + job + ".txt")).write_text(log, encoding="utf8")
        logged = set()
        for block in re.split(r"(?=\|\s*id_\d+\s*\|)", log)[1:]:
            case = int(re.match(r"\|\s*id_(\d+)", block)[1])
            verdicts = re.findall(
                r"^\|\s*(?:gpu|cpu)_[^|]+\|[^\n]+\|\s*(True|False)\s*\|\s*$",
                block.split("\n[", 1)[0],
                re.M,
            )
            if len(verdicts) != 1:
                raise ValueError(f"Ambiguous ATK comparison for case {case} in job {job}")
            if case not in batch:
                raise ValueError("Log case absent from this job's suite")
            logged.add(case)
            observations.setdefault(case, []).append({"job": job, "passed": verdicts[0] == "True"})
            source_receipts[case] = receipt
        if logged != set(batch):
            raise ValueError("Incomplete comparisons in formal batch")
    t.update(
        report_path=str(report),
        report_status=analysis["verdict"]["status"].upper(),
        report_sha256=hashlib.sha256(report.read_bytes()).hexdigest(),
        jobs=ids,
    )
    t["case_observations"] = observations
    compared = resolve_observations(observations)
    rules = json.loads(
        (workspace / "01_generate/submission/test_suite.json").read_bytes()
    )
    executed_count = len(compared)
    observed = analysis["atk_observed"]
    if (
        not compared
        or len(rules) != executed_count
        or {r["id"] for r in rules} != set(compared)
        or observed["total_cases"] != executed_count
        or sum(compared.values()) != observed["accuracy_pass"]
        or len(compared) - sum(compared.values()) != observed["accuracy_false"]
    ):
        raise ValueError("Full native suite and verified ATK comparisons do not agree")
    t["comparisons"] = compared
    failed = sorted(case for case, passed in compared.items() if not passed)
    if failed:
        from ..hardware.replay import replay
        case_id = failed[0]
        # Publish only the frozen reference runner needed for independent replay.
        remote = queue.cfg["root"].rstrip("/") + "/.runs/rasbot-reference-" + run["id"]
        relative = "tasks/" + t["slug"] + "/02_atk_run"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name in fixed:
                if name.startswith(relative + "/atk_runnable/"):
                    archive.add(frozen / name, arcname=name)
            config_info = tarfile.TarInfo(relative + "/atk_run_config.json")
            config_info.size = len(config_bytes)
            archive.addfile(config_info, io.BytesIO(config_bytes))
        queue.execute("mkdir -p " + shlex.quote(remote) + " && tar xzf - -C " + shlex.quote(remote),
                      buffer.getvalue())
        route = artifacts / "replay-route.tmp"
        route.write_text(json.dumps(run["queue_route"]), encoding="utf8")
        route.replace(artifacts / "replay-route.json")
        if (artifacts / "cancel").exists():
            raise ValueError("Evaluation cancelled")
        t["reproduction"] = replay(queue, artifacts / "reproduction", t["task_id"], remote,
                                   t["slug"], source_receipts[case_id], case_id, executed_rows[case_id])
    suite = workspace / "01_generate/submission/test_suite.json"
    atk = artifacts / "executed-suite.json"
    atk.write_text(json.dumps([executed_rows[i] for i in sorted(executed_rows)], ensure_ascii=False), encoding="utf8")
    t["verified_input"] = str(atk)
    final = analysis["atk_observed"]["total_cases"]
    result = dict(
        workspace=str(workspace),
        verified_input=str(atk),
        validation=dict(
            passed=True,
            expected_count=final,
            actual_count=final,
            suite_sha256=hashlib.sha256(suite.read_bytes()).hexdigest(),
            atk_input_sha256=hashlib.sha256(atk.read_bytes()).hexdigest(),
        ),
        agent_manifest={"protected": protected},
        native_report=t["report_path"],
    )
    t["evidence_hashes"] = {
        str(p.relative_to(workspace)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in workspace.rglob("*")
        if p.is_file() and p.resolve() == p and not p.is_relative_to(workspace / "02_atk_run/atk_output")
        and "python_deps" not in p.parts and "__pycache__" not in p.parts
    }
    t["evaluation_hashes"] = {
        p.relative_to(artifacts).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in artifacts.rglob("*") if p.is_file() and (p.parent.name == "reproduction"
        or p.name.startswith(("receipt-", "log-")) or p.name in ("executed-suite.json", "shared-inputs.sha256"))
    }
    return result
