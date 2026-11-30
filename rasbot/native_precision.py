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
from pathlib import Path, PurePosixPath
from .core import now
from .evidence import focused_receipt, formal_job_ids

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


def trial_context(run):
    context = "本任务分配的远端工作区：" + remote_workspace(run)
    if run.get("flexible_cases"):
        context += "\n本任务的用例数由私有工作区的 max_cases 给出，可在 1 至模板上限内选择。"
    return context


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
    artifacts = Path(run["root"]) / "evaluation"
    artifacts.mkdir(exist_ok=True)
    queue = Queue(run["queue_route"])
    cancelled = (artifacts / "cancel").exists
    ws = remote_workspace(run)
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
    expected = actual_config["max_cases"]
    observed = analysis["atk_observed"]
    if (
        not compared
        or len(rules) != expected
        or len(compared) != expected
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
        row = c.execute("SELECT body FROM task_workflows WHERE task_id=?",
                        (trial["task_id"],)).fetchone()
    if row is None:
        return evidence_failure(evo, run, trial, "找不到试验对应的精度工作流")
    flow = json.loads(row[0])
    if flow["state"] not in ("task_succeeded", "inconclusive"):
        return run
    task = evo.store.get(trial["task_id"])
    if has_manual_input(task):
        if trial.get("evaluation", {}).get("state") == "running":
            if stop_evaluation(evo, trial):
                return run
            trial["evaluation"].update(state="cancelled", finished=now())
        return evidence_failure(evo, run, trial, "演进试验存在人工会话干预")
    if flow["state"] != "task_succeeded" or task["state"] != "task_succeeded" or task["version"] != run[trial["role"]]:
        reason = flow.get("reason") or ("实际执行版本与冻结版本不符" if task["version"] != run[trial["role"]]
                                         else "精度工作流未完成")
        return evidence_failure(evo, run, trial, reason)
    if task["result"].get("evaluation_error"):
        return evidence_failure(evo, run, trial, task["result"]["evaluation_error"])
    from .precision_evaluation import poll
    if run["state"] != "native_evaluation":
        trial["terminal_state"] = task["state"]
        trial["evaluation"] = dict(id="evaluation-" + trial["task_id"], started=now(), state="running")
        run["state"] = "native_evaluation"
        return evo.save(run, "Precision evaluation started after execution completed")
    try:
        outcome = poll(evo, flow, trial)
        if outcome is None:
            return run
        trial["evaluation"].update(state=outcome["state"], finished=outcome["finished"],
                                   seconds=outcome["seconds"])
        if "error" in outcome:
            return evidence_failure(evo, run, trial, outcome["error"])
        flow["trials"] = [outcome["trial"]]
        reproduction = outcome["trial"].get("reproduction")
        trial["evaluation"]["hardware_jobs"] = [reproduction] if reproduction else []
        trial["evaluation_result"] = outcome["result"]
        task["result"].update(outcome["result"])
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
    shared = Path(flow["root"]) / "evaluation/shared-inputs.sha256"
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
                "evaluation_hashes",
                "verified_input",
                "suite_jobs",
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

# Protocol owned by the Precision adapter. The controller supplies a frozen
# experiment and consumes the resulting tasks and independent decision.
states = {'diagnosis_pending', 'native_cell', 'native_evaluation'}
evaluator_modules = ('agent_runtime.py', 'evaluation_policy.py', 'meta_evaluation.py', 'risk_profile.py', 'analysis.py', 'development_checks.py', 'evidence.py', 'task_contract.py', 'precision_development.py', 'precision_package.py', 'precision_toolchain.py', 'toolchain_contracts.py', 'precision_warnings.py', 'hardware.py', 'queue_probe.py', 'environment.py', 'ssh_command.py', 'full_cycle.py', 'ordinary_precision.py', 'precision_workflow.py', 'native_precision.py', 'precision_evaluation.py', 'precision_replay.py', 'precision_bench.py', 'quality.py')

def check_ready(store):
    from .hardware import require_config
    require_config(store)

def configured(run):
    return run['policy'].get('hardware', {}).get('protocol') == 'native-cycle'

def promotion_valid(run):
    from .precision_bench import POLICY, BASIS
    return (run.get('policy', {}).get('promotion_policy') == POLICY
            and run.get('decision', {}).get('basis') == BASIS)

def initialize(evo, run):
    root = Path(run['root'])
    paths = [freeze_trial_inputs(evo.runtime.repo, root, slug) for slug in run['slugs']]
    paths.extend([evo.store.root / 'hardware.json', evo.runtime.repo / 'scripts/verify_precision_report.py'])
    for path in paths:
        run['assets'][str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
    run['policy']['hardware'] = {'protocol': 'native-cycle'}
    run['state'] = 'diagnosis_pending'

def pool(runtime, agent):
    return agent.catalog() if (runtime.store.root / 'ssh-session.json').is_file() else []

def recommend(agent, pool):
    return dict(agent_id=agent.id,agent_name=agent.name,goal=agent.evolution_goal,
                task_titles={s:agent.title(s) for s in pool},source_ids=[],slugs=[],
                source_choices=[],pool=pool,ready=False,reason='请选择诊断算子和评测任务' if pool else '请检查硬件队列配置和算子目录',
                alternative_count=0,policy='full-cycle')

def validate_selection(slugs, source_ids):
    if source_ids:
        raise ValueError('Precision diagnosis uses the current baseline')
    if not isinstance(slugs, list) or len(slugs) < 2 or len(set(slugs)) != len(slugs):
        raise ValueError('请选择一个诊断算子和至少一个不同的独立评测算子。')

def stop_evaluation(evo, trial):
    from .precision_evaluation import stop
    return stop(evo, trial)
