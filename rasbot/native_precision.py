"""Freeze precision experiment inputs and evaluate evidence from shared execution."""

import hashlib
import io
import json
import re
import shlex
import subprocess
import sys
import tarfile
import uuid
from pathlib import Path

from .hardware import Queue


def freeze_trial_inputs(repo, root, slug):
    from .ordinary_precision import copy_fixed_files, _io_path
    folder = root / "fixed" / slug
    folder.mkdir(parents=True)
    folder = _io_path(folder)
    copy_fixed_files(repo, folder, slug)
    manifest = folder.parent / (slug + ".json")
    files = {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
             for p in sorted(folder.rglob("*")) if p.is_file()}
    manifest.write_text(json.dumps(files, sort_keys=True), encoding="utf8")
    return root / "fixed" / manifest.name


def trial_inputs(store, run, slug):
    return store.root / "evolution" / run["experiment_id"] / "fixed" / slug


def remote_workspace(run):
    config = run["queue_route"]
    return config["root"].rstrip("/") + "/.runs/rasbot-" + run["id"]


def trial_prompt(run):
    prompt = ("\n本次配对试验仅使用远端工作区 " + remote_workspace(run)
              + "。将本机工作区内容同步至该目录并从此提交，按原作业 ID 取回证据。")
    if run.get("flexible_cases"):
        prompt += ("本次预算为模板 max_cases 的上限。可在私有工作区选取 1 至上限的数量，"
                   "同步修改工作区 max_cases 和覆盖账本 expected_case_count，其余配置保持冻结。")
    return (prompt + "正式用例与聚焦诊断结果分开统计。交付前在本机执行 "
            "scripts/verify_precision_report.py --task-dir 检查本轮工作区，并保留校验结果。")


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


def verify_task_config(frozen, workspace, flexible_cases):
    """Only a benchmark workspace may choose a smaller execution count."""
    expected = frozen
    limit = None
    if flexible_cases:
        limit, chosen = frozen["max_cases"], workspace.get("max_cases")
        if type(limit) is not int or type(chosen) is not int or not 1 <= chosen <= limit:
            raise ValueError("Invalid native suite size for the frozen task budget")
        expected = dict(frozen, max_cases=chosen)
    if expected != workspace:
        raise ValueError("Task configuration differs from frozen source")
    return limit


def evaluate_trial(driver, run, t):
    from .ordinary_precision import _io_path
    from .precision_package import snapshot
    workspace = Path(run["workspace"])
    execution = _io_path(Path(run["execution_directory"]))
    frozen = _io_path(trial_inputs(driver.store, run, t["slug"]))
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
    queue = Queue(run["queue_route"])
    ws = remote_workspace(run)
    queue_hashes = queue.execute("bash -o pipefail -c " + shlex.quote(
        "find -L atk_queue -type f ! -path '*/__pycache__/*' ! -name '*.pyc' -print0 "
        "| LC_ALL=C sort -z | xargs -0 -r sha256sum"))
    (Path(run["root"]) / "shared-inputs.sha256").write_bytes(manifest.read_bytes() + queue_hashes)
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
    configured = json.loads((frozen / "tasks" / t["slug"] / config_name).read_bytes())
    actual_config = json.loads((workspace / config_name).read_bytes())
    case_limit = verify_task_config(configured, actual_config, run.get("flexible_cases", False))
    if case_limit is not None:
        t["case_limit"] = case_limit
    from .agent_runtime import protected_digest
    protected = protected_digest(workspace)
    reference = protected_digest(frozen / "tasks" / t["slug"])
    generated = {"01_generate/interfaces/constraints.md"} - reference.keys()
    if {k: v for k, v in protected.items() if k != config_name and k not in generated} != {
            k: v for k, v in reference.items() if k != config_name}:
        raise ValueError("Protected task assets differ from the frozen template")
    report = workspace / "03_report/analysis.json"
    analysis = json.loads(report.read_bytes())
    if analysis["task"]["slug"] != t["slug"]:
        raise ValueError("Incorrect native report operator")
    ids = analysis["evidence"]["job_ids"]
    if not ids or not all(
        isinstance(j, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", j) for j in ids
    ):
        raise ValueError("Missing native queue job IDs")
    observations = {}
    source_receipts = {}
    for job in dict.fromkeys(ids):
        filename = shlex.quote(job + ".json")
        raw_receipt = queue.read_remote(f"if test -f .atk_queue/completed/{filename}; then "
                                        f"cat .atk_queue/completed/{filename}; else cat .atk_queue/failed/{filename}; fi")
        receipt = json.loads(raw_receipt)
        if receipt["job_id"] != job or receipt["workspace"] != ws:
            raise ValueError("Native job receipt mismatch")
        (workspace / (job + ".json")).write_bytes(raw_receipt)
        suite = receipt["test_suite_json"]
        if suite != "02_atk_run/atk_input/test_suite.atk.json":
            continue
        if receipt["status"] != "completed" or receipt["result_exit_code"] != 0:
            raise ValueError("Formal ATK job did not complete successfully")
        inputs = {name: value for name, value in protected.items() if name.startswith("02_atk_run/")}
        inputs[suite] = hashlib.sha256((workspace / suite).read_bytes()).hexdigest()
        checks = "".join(f"{value}  {name}\n" for name, value in sorted(inputs.items()))
        queue.execute("cd " + shlex.quote(ws) + " && sha256sum --quiet -c -", checks.encode())
        output = ws + "/02_atk_run/atk_output/job-" + str(int(receipt["output_index"]))
        log = queue.read_remote(
            "find -L " + shlex.quote(output) + " -name atk.log -exec cat {} " + shlex.quote(";")
        ).decode(errors="replace")
        (workspace / (job + ".log")).write_text(log, encoding="utf8")
        for block in re.split(r"(?=\|\s*id_\d+\s*\|)", log)[1:]:
            case = int(re.match(r"\|\s*id_(\d+)", block)[1])
            verdicts = re.findall(
                r"^\|\s*(?:gpu|cpu)_[^|]+\|[^\n]+\|\s*(True|False)\s*\|\s*$",
                block.split("\n[", 1)[0],
                re.M,
            )
            if len(verdicts) != 1:
                raise ValueError(f"Ambiguous ATK comparison for case {case} in job {job}")
            observations.setdefault(case, []).append({"job": job, "passed": verdicts[0] == "True"})
            source_receipts[case] = receipt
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
    expected = actual_config["max_cases"]
    observed = analysis["atk_observed"]
    if analysis["verdict"]["status"] == "blocked" and not compared:
        raise ValueError("No measured ATK accuracy: " + analysis["verdict"]["reason_code"] + " - "
                         + analysis["verdict"].get("summary", ""))
    if (
        len(rules) != expected
        or {r["id"] for r in rules} != set(compared)
        or observed["total_cases"] != expected
        or sum(compared.values()) != observed["accuracy_pass"]
        or len(compared) - sum(compared.values()) != observed["accuracy_false"]
    ):
        raise ValueError("Full native suite and verified ATK comparisons do not agree")
    t.update(
        comparisons=compared,
        dtype_count=len(
            {
                x["dtype"]
                for r in rules
                for x in r.get("inputs", [])
                if isinstance(x, dict) and "dtype" in x
            }
        ),
    )
    failed = sorted(case for case, passed in compared.items() if not passed)
    if failed:
        from .precision_replay import replay
        case_id = failed[0]
        # Publish only the frozen reference runner needed for independent replay.
        remote = queue.cfg["root"].rstrip("/") + "/.runs/rasbot-reference-" + run["id"]
        relative = "tasks/" + t["slug"] + "/02_atk_run"
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name in fixed:
                if name.startswith(relative + "/atk_runnable/") or name == relative + "/atk_run_config.json":
                    archive.add(frozen / name, arcname=name)
        queue.execute("mkdir -p " + shlex.quote(remote) + " && tar xzf - -C " + shlex.quote(remote),
                      buffer.getvalue())
        t["reproduction"] = replay(queue, workspace / "reproduction", t["task_id"], remote,
                                   t["slug"], source_receipts[case_id], case_id)
    suite = workspace / "01_generate/submission/test_suite.json"
    atk = workspace / "02_atk_run/atk_input/test_suite.atk.json"
    final = analysis["atk_observed"]["total_cases"]
    result = dict(
        workspace=str(workspace),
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
    return result


def enqueue(evo, run):
    idx = len(run["trials"])
    role = ("baseline", "candidate")[idx % 2]
    slug = run["slugs"][idx // 2]
    request_id = uuid.uuid5(uuid.NAMESPACE_URL, f"rasbot:{run['id']}:{idx}:{slug}:{role}").hex
    tid = evo.runtime.create("precision", slug, run[role], workflow=True,
                             request_id=request_id, workflow_model=run["model"], flexible_cases=idx >= 2, evolution_trial=True, experiment_id=run["id"])
    run["trials"].append(dict(task_id=tid, slug=slug, role=role))
    run["state"] = "native_cell"
    return evo.save(run, "Native " + role + " task started: " + slug)


def cycle(evo, run):
    if run["state"] == "diagnosis_pending":
        return enqueue(evo, run)
    trial = run["trials"][-1]
    from .full_cycle import evidence_failure, has_manual_input, retry_read
    with evo.store.connect() as c:
        row = c.execute("SELECT body FROM precision_workflows WHERE task_id=?",
                        (trial["task_id"],)).fetchone()
    if row is None:
        return evidence_failure(evo, run, trial, "找不到试验对应的精度工作流")
    flow = json.loads(row[0])
    if flow["state"] not in ("completed", "inconclusive"):
        return run
    task = evo.store.get(trial["task_id"])
    if has_manual_input(task):
        return evidence_failure(evo, run, trial, "演进试验存在人工会话干预")
    if flow["state"] != "completed" or task["version"] != run[trial["role"]]:
        reason = flow.get("reason") or ("实际执行版本与冻结版本不符" if flow["state"] == "completed"
                                         else "精度工作流未完成")
        return evidence_failure(evo, run, trial, reason)
    if task["result"].get("evaluation_error"):
        return evidence_failure(evo, run, trial, task["result"]["evaluation_error"])
    try:
        collect_cell(evo, run, trial, flow, task)
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, FileNotFoundError, NotADirectoryError) as exc:
        return evidence_failure(evo, run, trial, exc)
    except OSError as exc:
        return retry_read(evo, run, trial, exc)
    if len(run["trials"]) == 1:
        run["state"] = "planned"
        return evo.save(run, "Full native baseline retained for comparison")
    if len(run["trials"]) < 2 * len(run["slugs"]):
        return enqueue(evo, run)
    from .full_cycle import finish

    return finish(evo, run)


def collect_cell(evo, run, trial, flow, task):
    from .evolution import trajectory
    from .meta_evaluation import evaluate

    t = flow["trials"][0]
    shared = Path(flow["root"]) / "shared-inputs.sha256"
    trial["shared_inputs_sha256"] = hashlib.sha256(shared.read_bytes()).hexdigest()
    for previous in run["trials"][:-1]:
        if previous["slug"] == trial["slug"] and previous["shared_inputs_sha256"] != trial["shared_inputs_sha256"]:
            raise ValueError("基线与候选使用的共享 PrecisionTesting 文件不同")
    trial.update(
        {
            k: t[k]
            for k in (
                "report_path",
                "report_sha256",
                "report_status",
                "jobs",
                "dtype_count",
                "comparisons",
                "evidence_hashes",
            )
        }
    )
    trial.update(
        terminal_state=task["state"],
        trajectory=trajectory(task),
        passed=True,
        comparable=True,
    )
    if "case_limit" in t:
        trial["case_limit"] = t["case_limit"]
    if "reproduction" in t:
        trial["reproduction"] = t["reproduction"]
    metrics = evaluate(task, evo.runtime.repo, evo.store.root / "tool-deps")
    trial["meta_evaluation"] = metrics
    if len(run["trials"]) == 1:
        run["evidence"] = [
            dict(
                trial["trajectory"],
                source="current_baseline",
                analysis=json.loads(Path(t["report_path"]).read_bytes()),
                jobs=t["jobs"],
            )
        ]
