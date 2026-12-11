"""Start the versioned PrecisionTesting workflow in the selected engine and collect task evidence."""
import hashlib
import json
import re
import shlex
import shutil
import sys
import subprocess
from pathlib import Path

from ..hardware import SSH_COMMAND
from rasbot.engines.contract import PromptNotSent, owns_session, turn_receipt
from rasbot.core import _io_path, now
from rasbot.engines.models import apply_model
from rasbot.task_management.sessions import save_session_snapshot
from .inputs import remote_workspace
from .evidence import (PRIMARY_REPORT_PATHS, comparison_count, execution_rounds, focused_receipt,
                       formal_job_ids, is_focused_job, receipt_can_advance, reconcile_rounds,
                       workspace_job_hint, workspace_queue_evidence)


def _git_names(stream):
    pending = b""
    while chunk := stream.read(64 * 1024):
        *names, pending = (pending + chunk).split(b"\0")
        for name in names:
            yield name.decode("utf-8")
    if pending:
        raise ValueError("Incomplete git ls-files output")


def version_source_paths(store, version):
    """Paths owned by this version lineage, including files removed by descendants."""
    paths, seen = set(), set()
    with store.connect() as db:
        while version is not None:
            if version in seen:
                raise ValueError("Cyclic execution version ancestry")
            seen.add(version)
            row = db.execute("SELECT parent, body FROM versions WHERE id=?", (version,)).fetchone()
            if row is None:
                raise ValueError("Missing execution version ancestor: " + version)
            files = json.loads(row[1]).get('execution_files', {})
            from rasbot.source_package import safe_path
            if not isinstance(files, dict) or any(not safe_path(name) for name in files):
                raise ValueError("Invalid execution version source paths")
            paths.update(files)
            version = row[0]
    return paths


def adopted_execution_tree(repo, root, files, slug, fixed_root=None, *, source_paths=()):
    from rasbot.source_package import materialize
    from ..package import validate_files
    validate_files(files)
    # The complete snapshot is authoritative, including deletion of auxiliary files.
    destination = _io_path(root)
    owned = set(source_paths) | set(files)
    materialize(destination, files)
    if fixed_root is None:
        copy_fixed_files(repo, destination, slug, candidate_names=owned)
    else:
        frozen = _io_path(fixed_root)
        manifest = json.loads((frozen.parent / (slug + ".json")).read_bytes())
        for name, expected in manifest.items():
            if name in owned: continue
            source, target = frozen / name, destination / name
            if source.resolve() != source:
                raise ValueError("Unsupported fixed source link: " + name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                raise ValueError("Fixed execution source changed: " + name)
        # Each Harness receives its own editable copies of the task defaults.
        from ..package import WORKSPACE_DEFAULTS
        for relative in WORKSPACE_DEFAULTS:
            name = Path("tasks") / slug / relative
            source = _io_path(repo) / name
            if source.resolve() != source:
                raise ValueError("Unsupported task default link: " + relative)
            if source.is_file():
                target = destination / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
    return root


def copy_fixed_files(repo, destination, slug, *, include_defaults=True, candidate_names=()):
    from ..package import WORKSPACE_DEFAULTS, editable, git_executable
    defaults = {f"tasks/{slug}/{name}" for name in WORKSPACE_DEFAULTS}
    source_root = _io_path(repo)
    command = [git_executable(), "-C", str(repo), "ls-files", "-co", "--exclude-standard", "--deduplicate", "-z"]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as git:
        with git.stdout as stream:
            for name in _git_names(stream):
                # Keep shared files directly under tasks/, and only this operator's subtree.
                if name.startswith("tasks/") and "/" in name[6:] and not name.startswith(f"tasks/{slug}/"):
                    continue
                if not include_defaults and name in defaults:
                    continue
                if name in candidate_names or editable(name) or name.partition("/")[0] in {".runs", ".atk_queue", ".venv", ".venv-atk-queue"}:
                    continue
                source = source_root / name
                if not source.is_file():
                    continue
                if source.resolve() != source:
                    raise ValueError("Unsupported fixed source link: " + name)
                target = destination / name
                target.parent.mkdir(parents=True, exist_ok=True)
                # Current CPython uses native CopyFile2 on Windows, allowing ReFS block cloning.
                shutil.copy2(source, target)
        if git.wait():
            raise subprocess.CalledProcessError(git.returncode, command)


def prepare_workspace(repo, run):
    slug = run["trials"][0]["slug"]
    root = Path(run["root"]) / "workspace"
    root.mkdir(parents=True, exist_ok=True)
    process = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(repo / "scripts/create_workspace.py"),
         "--source-dir", str(repo / "tasks" / slug), "--workspace-root", str(root)],
        cwd=repo, capture_output=True, text=True, encoding="utf8",
    )
    if process.returncode:
        raise ValueError("PrecisionTesting 工作区创建失败：" + process.stderr[-1500:])
    workspace = Path(process.stdout.strip()).resolve(strict=True)
    if workspace.parent != root or not workspace.is_dir():
        raise ValueError("PrecisionTesting 返回了任务目录之外的工作区")
    return workspace


def _fallback_job_ids(data):
    """Extract candidate queue job IDs from non-standard analysis.json layouts."""
    raw = data.get("jobs")
    found = []
    def collect(item):
        if isinstance(item, str):
            if re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", item) and item not in found:
                found.append(item)
        elif isinstance(item, dict):
            for key in ("job_id", "id"):
                val = item.get(key)
                if isinstance(val, str):
                    collect(val)
    if isinstance(raw, list):
        for entry in raw:
            collect(entry)
    elif isinstance(raw, dict):
        for entry in raw.values():
            collect(entry)
    return found


def observe(run):
    trial = run["trials"][0]
    trial.pop("report_path", None)
    ws = Path(run["workspace"])
    report = ws / "03_report"
    result = {"workspace": str(ws), "collection": "未发现报告", "analysis_status": "missing", "jobs": []}
    if ws.resolve().parent != Path(run["root"]) / "workspace" or report.resolve() != report:
        return result
    for name in PRIMARY_REPORT_PATHS:
        src = ws / name
        if src.is_file() and src.resolve() == src:
            result["collection"] = "已收集报告"
            trial["report_path"] = str(src)
            break
    analysis = report / "analysis.json"
    if analysis.is_file() and analysis.resolve() == analysis:
        parsed_data = None
        try:
            data = json.loads(analysis.read_bytes())
            if not isinstance(data, dict):
                raise ValueError("analysis.json 顶层必须是 JSON 对象")
            parsed_data = data
            result["analysis_status"] = "parsed"
            evidence = data.get("evidence")
            if isinstance(evidence, dict):
                jobs = evidence.get("job_ids", [])
                if isinstance(jobs, list) and all(isinstance(job, str) for job in jobs):
                    result["report_job_ids"] = jobs
                    result["jobs"] = list(jobs)
                    try:
                        formal = formal_job_ids(evidence)
                    except ValueError:
                        formal = None
                    if formal is not None:
                        result["formal_job_ids"] = formal
            if not result["jobs"]:
                for job in _fallback_job_ids(data):
                    if job not in result["jobs"]:
                        result["jobs"].append(job)
            if isinstance(data.get("rounds"), dict) or "focused_recheck" in data:
                try:
                    rounds = execution_rounds(data)
                except ValueError:
                    rounds = []
                if rounds:
                    result["execution_rounds"] = rounds
                    for item in rounds:
                        job = item["job_id"]
                        if job and job not in result["jobs"]:
                            result["jobs"].append(job)
            verdict = data.get("verdict")
            if isinstance(verdict, dict):
                status = str(verdict.get("status", "")).lower()
                if status == "blocked":
                    result["delivery_issue"] = "精度比较受阻"
                elif verdict.get("comparison_trustworthy") is False:
                    result["delivery_issue"] = "精度比较结果不可核验"
                if "delivery_issue" in result:
                    result["delivery_reason"] = verdict.get("summary") or result["delivery_issue"]
                    if verdict.get("reason_code"):
                        result["reason_code"] = verdict["reason_code"]
        except (ValueError, OSError, AttributeError, TypeError):
            if isinstance(parsed_data, dict):
                for job in _fallback_job_ids(parsed_data):
                    if job not in result["jobs"]:
                        result["jobs"].append(job)
            result["analysis_status"] = "invalid"
    local, _, _ = workspace_queue_evidence(ws)
    result["jobs"].extend(job for job in local if job not in result["jobs"])
    if local:
        result["queue_receipts"] = list(local.values())
    job = workspace_job_hint(ws)
    if job and job not in result["jobs"]:
        result["jobs"].append(job)
    return result


def queue_status(config, result, *, retry=False):
    ids = result.get("jobs") or []
    if not ids:
        return
    from ..hardware.atk_queue import Queue
    commands = []
    for job in ids:
        if isinstance(job, str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", job):
            commands.append(f'for state in completed failed running jobs; do f=".atk_queue/$state/{job}.json"; '
                            'if test -f "$f"; then cat "$f"; echo; break; fi; done')
    if not commands:
        return
    queue = Queue(config)
    read = queue.read_remote if retry else queue.execute
    raw = read("; ".join(commands), timeout=15).decode()
    decoder = json.JSONDecoder()
    receipts = {r["job_id"]: r for r in result.get("queue_receipts", [])}
    while raw.strip():
        receipt, end = decoder.raw_decode(raw.lstrip())
        raw = raw.lstrip()[end:]
        if not isinstance(receipt, dict):
            raise ValueError("队列回执必须是 JSON 对象")
        if receipt.get("job_id") in ids:
            entry = receipts.setdefault(receipt["job_id"], {})
            if focused_receipt(receipt):
                entry["focused"] = True
            if not receipt_can_advance(entry.get("status"), receipt.get("status")):
                continue
            entry.update({k: receipt[k] for k in
                ("job_id", "status", "device_id", "started_at", "submitted_at", "finished_at", "cancel_reason", "result_reason", "test_suite_json", "workspace", "output_index", "result_exit_code") if k in receipt})
    result["queue_receipts"] = list(receipts.values())


def observe_atk_logs(config, result, *, expected_workspace="", local_workspace="", retry=False):
    """Discover all ATK receipts belonging to this task's workspace and verify formal logs/xlsx."""
    if not isinstance(config, dict) or not all(config.get(k) for k in ("root", "queue_role", "bridge")):
        raise ValueError("缺少队列连接配置，无法读取 ATK 队列和真机日志")
    if not expected_workspace and not local_workspace:
        raise ValueError("缺少当前任务的远端工作区绑定，无法核验 ATK 作业归属")
    from ..hardware import atk_log_summary
    from ..hardware.atk_queue import Queue
    script = Path(atk_log_summary.__file__).read_bytes()
    payload = {
        "mode": "workspace",
        "expected_workspace": expected_workspace,
        "local_workspace": local_workspace,
        "formal_job_ids": result.get("formal_job_ids"),
    }
    command = "python3 -I - " + shlex.quote(json.dumps(payload, ensure_ascii=False))
    queue = Queue(config)
    if retry:
        raw = queue.read_remote(command, timeout=60, data=script, require_output=True)
    else:
        raw = queue.execute(command, script, timeout=60)
    outcome = json.loads(raw.decode("utf-8"))
    if not isinstance(outcome, dict) or outcome.get("status") != "verified":
        raise ValueError("ATK 队列和日志核验返回格式无效")
    receipts = outcome.get("receipts")
    if not isinstance(receipts, list):
        raise ValueError("ATK 队列回执扫描结果格式无效")
    result["queue_discovery"] = "workspace"
    result["queue_receipts"] = receipts
    result["jobs"] = [r["job_id"] for r in receipts if isinstance(r, dict) and r.get("job_id")]
    summary = outcome.get("summary")
    if isinstance(summary, dict) and summary.get("status") == "verified":
        result["atk_log_observed"] = summary
    else:
        result.pop("atk_log_observed", None)


def _atk_log_failure_reason(log_obs):
    errors = log_obs.get("job_errors") or []
    if errors:
        return "ATK 真机日志核验失败：" + "；".join(str(item) for item in errors)
    total = log_obs.get("total_cases", 0)
    done = log_obs.get("comparison_count", 0)
    parts = [f"共 {total} 例，有效比较 {done} 例"]
    for key, label in (
        ("execution_error", "执行错误"),
        ("missing_log", "缺少日志"),
        ("ambiguous", "结果不明确"),
        ("accuracy_unavailable", "不可比较"),
    ):
        count = log_obs.get(key, 0)
        if count:
            parts.append(f"{label} {count} 例")
    return "ATK 真机日志核验未通过：" + "，".join(parts)


def assess_delivery(run, result):
    category = result.get("delivery_issue")
    receipts = result.get("queue_receipts", [])
    by_job = {r["job_id"]: r for r in receipts if r.get("job_id")}
    formal_ids = result.get("formal_job_ids")
    workspace_scanned = result.get("queue_discovery") == "workspace"
    cited = set(formal_ids or (() if workspace_scanned else (result.get("report_job_ids") or ())))
    completed = any(
        r.get("status") == "completed"
        and not is_focused_job(r)
        and (not cited or r.get("job_id") in cited)
        for r in receipts
    )
    for receipt in receipts:
        if receipt.get("status") == "failed":
            result.setdefault("failed_job_ids", []).append(receipt["job_id"])
    formal_issues = []
    checked_formal = set(formal_ids or ())
    if formal_ids:
        for job_id in formal_ids:
            rec = by_job.get(job_id)
            if rec is None:
                formal_issues.append(f"正式作业 {job_id} 缺少归属当前任务的回执")
            elif is_focused_job(rec):
                formal_issues.append(f"正式作业 {job_id} 实际为聚焦诊断作业")
            elif rec.get("status") != "completed":
                formal_issues.append(f"正式作业 {job_id} 未完成（{rec.get('status') or '未知'}）")
    elif not workspace_scanned:
        for job_id in result.get("report_job_ids") or ():
            if job_id not in by_job:
                formal_issues.append(f"作业 {job_id} 缺少回执")
    for rec in receipts:
        if is_focused_job(rec) or rec.get("job_id") in checked_formal:
            continue
        if rec.get("status") in ("queued", "pending", "running"):
            formal_issues.append(f"正式作业 {rec['job_id']} 仍在执行中（{rec['status']}）")
    if not category and not run["trials"][0].get("report_path"):
        category = "缺少测试报告"
    if not category and formal_issues:
        category = "报告中的正式作业未完成"
        result["delivery_reason"] = "；".join(formal_issues)
    if not category and not completed:
        category = "缺少可核验的 ATK 作业完成回执"
    round_issues = reconcile_rounds(result.get("execution_rounds", []), receipts)
    if round_issues:
        reason = "；".join(round_issues)
        if category:
            reason = f"{result.get('delivery_reason') or category}；{reason}"
        else:
            category = "测试轮次未完成"
        result["delivery_reason"] = reason
    log_obs = result.get("atk_log_observed")
    if isinstance(log_obs, dict) and log_obs.get("status") == "verified":
        result["comparison_source"] = "atk_log"
        result["comparison_count"] = log_obs.get("comparison_count", 0)
        result["all_cases_compared"] = bool(log_obs.get("all_cases_compared"))
        if not category:
            if result["all_cases_compared"]:
                unavailable = log_obs.get("accuracy_unavailable", 0)
                flaky = log_obs.get("non_deterministic", 0)
                if unavailable or flaky:
                    notes = [
                        f"共 {log_obs['total_cases']} 例执行成功，有效比较 {log_obs['comparison_count']} 例"
                        f"（通过 {log_obs['accuracy_pass']}，失败 {log_obs['accuracy_false']}）"
                    ]
                    if unavailable:
                        notes.append(f"其中 {unavailable} 例被 ATK 标为不可比较（NaN/Inf 等）")
                    if flaky:
                        notes.append(f"其中 {flaky} 例在复测中结果存在波动")
                    result["delivery_notice"] = "ATK 真机核验通过：" + "，".join(notes)
            else:
                no_valid = (
                    result["comparison_count"] == 0
                    and not log_obs.get("job_errors")
                    and log_obs.get("execution_error", 0) == 0
                    and log_obs.get("missing_log", 0) == 0
                    and log_obs.get("ambiguous", 0) == 0
                )
                category = "无有效精度比较" if no_valid else "正式精度比较未完成"
                result["delivery_reason"] = _atk_log_failure_reason(log_obs)
                result.pop("reason_code", None)
    elif not category:
        category = "缺少可核验的 ATK 真机日志"
        result["delivery_reason"] = result.get("atk_log_observation_error") or category
    result["delivery_status"] = "insufficient" if category else "verified"
    if category:
        result["delivery_issue"] = category
        result.setdefault("delivery_reason", category)
        codes = {"缺少测试报告": "missing_report",
                 "无有效精度比较": "no_completed_case_results",
                 "精度比较受阻": "comparison_blocked",
                 "正式精度比较未完成": "comparison_incomplete",
                 "测试轮次未完成": "round_incomplete",
                 "精度比较结果不可核验": "comparison_untrustworthy",
                 "缺少可核验的 ATK 作业完成回执": "missing_completed_receipt",
                 "缺少可核验的 ATK 真机日志": "missing_atk_log",
                 "报告中的正式作业未完成": "formal_job_incomplete"}
        result.setdefault("reason_code", codes.get(category, "delivery_invalid"))


def hardware_context(cfg):
    return (f'已连接的队列节点：{cfg["queue_role"]}；队列根目录：{cfg["root"]}；ATK 目标：--server {cfg["server"]}。'
            f'PowerShell 远端命令入口：& "{sys.executable}" "{SSH_COMMAND}" '
            f'"{cfg["bridge"]}" {cfg["queue_role"]} "COMMAND"。用 --stdin 传入文件字节，标准输出可取回文件。'
            f'远端工作区须与其他任务隔离。已连接的 SSH 角色：{"、".join(cfg["nodes"])}。')


# Run on the queue host. Only cancel jobs linked to this task's private workspace.
_CANCEL_ACTIVE = """
import json, re, subprocess, sys
from pathlib import Path
assigned_workspace, local_workspace = sys.argv[1:]
active = []
for folder in ("jobs", "running"):
    for path in (Path(".atk_queue") / folder).glob("*.json"):
        try:
            job = json.loads(path.read_bytes())
        except FileNotFoundError:
            continue
        name = job.get("job_id", "")
        workspace = Path(job.get("workspace") or ".")
        owned = bool(assigned_workspace) and workspace.resolve() == Path(assigned_workspace).resolve()
        if not owned and Path(".runs").resolve() in workspace.resolve().parents:
            try:
                origin = json.loads((workspace / ".workspace_origin.json").read_bytes())
                owned = bool(local_workspace) and origin.get("workspace_root") == local_workspace
            except (OSError, ValueError):
                pass
        if owned and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name):
            active.append(name)
            if job.get("terminal_intent") != "cancel" and job.get("lifecycle_state") != "cancel_requested":
                subprocess.run(["atk-queue", "cancel", "--queue-dir", ".atk_queue", name],
                               check=True, stdout=sys.stderr)
print(json.dumps(active))
"""


def stop_session(driver, run, task):
    client = driver.engine.client
    sid = task["result"]["session_id"]
    if not owns_session(client, task["result"]):
        raise ValueError("等待任务绑定的执行引擎连接")
    if run.get("close_uncertain_session"):
        # The intent was saved by the previous stop tick. Retrying close on a
        # locally closed session is safe, even after a restart or a queue error.
        client.close_session(sid)
        return True
    outcome, _ = client.observe_turn(sid)
    if outcome in ('succeeded', 'failed', 'interrupted'):
        return True
    ctx = client.session_context(sid)
    last = ctx[-1] if ctx else {}
    quiet = last.get("type") == "idle"
    if quiet and last.get("outcome") == "unknown":
        run["close_uncertain_session"] = True
        return False
    if not quiet and ("interrupt_marker" not in run or run["interrupt_marker"] != last.get("id")):
        client.interrupt_session(sid)
        run["interrupt_marker"] = last.get("id")
    return quiet or not ctx


def cancel_active_jobs(run):
    from ..hardware.atk_queue import QUEUE_PATH, Queue
    config = run["queue_route"]
    assigned_workspace = remote_workspace(run)
    command = QUEUE_PATH + " " + shlex.join(["python3", "-c", _CANCEL_ACTIVE, assigned_workspace,
                          str(Path(run["workspace"]).parent)])
    return json.loads(Queue(config).execute(command))


def stop_execution(driver, run, task):
    try:
        session_stopped = stop_session(driver, run, task)
    finally:
        # ATK may still be reachable while the execution engine is offline.
        active = cancel_active_jobs(run)
    return session_stopped and not active


def tick(driver, run):
    repo = driver.runtime.repo
    client = driver.engine.client
    tid = run["id"]
    task = driver.store.get(tid)
    if task["state"] == "cancelled":
        run.update(state="inconclusive", reason="Task cancelled")
        return driver.save(run)
    trial = run["trials"][0]
    if run["state"] == "generation":
        if "preparation_started_at" not in run:
            run["preparation_started_at"] = now()
            driver.save(run)
        bound = task['result'].get('engine_id')
        if bound and bound != client.engine_id:
            raise ValueError('无法连接任务绑定的执行引擎')
        with driver.store.connect() as c:
            row = c.execute("SELECT body FROM versions WHERE id=?", (task["version"],)).fetchone()
        body = json.loads(row[0])
        fixed_root = Path(run["fixed_inputs"]) if run.get("fixed_inputs") else None
        repo = adopted_execution_tree(repo, Path(run["root"]) / "execution", body["execution_files"], trial["slug"], fixed_root,
                                      source_paths=version_source_paths(driver.store, task["version"]))
        run["execution_directory"] = str(repo)
        client.prepare_execution_directory(repo)
        workspace = prepare_workspace(repo, run)
        run.update(state="opening_session", workspace=str(workspace), engine_url=client.url, engine_id=client.engine_id)
        from ..hardware.atk_queue import require_config
        run["queue_route"] = require_config(driver.store)
        environment = hardware_context(run["queue_route"])
        context = [f"本次已创建的 WORKSPACE_DIR：{workspace}。复用该目录。", environment]
        assigned = remote_workspace(run)
        if assigned:
            context.append("本任务分配的远端工作区：" + assigned)
        context_text = "\n\n".join(context)
        (Path(run["root"]) / "task-context.md").write_text(context_text, encoding="utf8")
        run["context_sha256"] = hashlib.sha256(context_text.encode()).hexdigest()
        slug = trial["slug"]
        prompt = (f"请对 tasks/{slug} 下的算子执行精度测试。"
                  "本次工作区与运行配置见 ../task-context.md。"
                  "请在本轮中跟进尚在运行的测试作业，等结果收齐并写好报告后再结束本轮；若任务已无法继续，请说明原因。")
        run["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
        driver.save(run)

        def bind_session(sid):
            return driver.store.remember_task_session(tid, client.engine_id, client.url, sid)

        sid = client.open_session(str(repo), on_created=bind_session)
        trial["session_id"] = sid
        if run.get("model") is not None:
            client.set_model(sid, run["model"])
        else:
            apply_model(driver.store, client, sid)
        if not driver.store.transition(tid, "queued", "engine_running",
                                      {"session_id": sid, "engine_url": client.url, "engine_id": client.engine_id, "native_workspace": str(repo)}):
            return
        run["state"] = "submission_unknown"
        driver.save(run)
        try:
            client.send_prompt(sid, prompt)
        except PromptNotSent:
            raise
        except (RuntimeError, OSError):
            return
        run["state"] = "session_running"
        return driver.save(run)
    if run["state"] == "opening_session":
        raise ValueError("Session creation interrupted before binding")
    if not owns_session(client, run):
        raise ValueError("Task bound to a different execution engine")
    try:
        ctx = client.session_context(trial["session_id"])
    except (RuntimeError, OSError):
        return
    receipt = turn_receipt(ctx)
    if not receipt:
        return
    if run["state"] == "submission_unknown" and not any(m.get("type") == "user" for m in ctx):
        return
    outcome = receipt.get("outcome")
    if outcome == "unknown" and run["state"] == "submission_unknown":
        return
    if task["state"] != "validating":
        if not driver.store.transition(tid, task["state"], "validating", task["result"]):
            return
    try:
        result = observe(run)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        result = {"collection": "收集失败：" + str(exc), "delivery_issue": "产物收集失败", "delivery_reason": str(exc)}
    try:
        queue_status(run["queue_route"], result, retry=True)
    except (ValueError, KeyError, OSError, RuntimeError, EOFError) as exc:
        result["queue_observation_error"] = str(exc)
    try:
        expected_ws = remote_workspace(run) if run.get("queue_route") and run.get("remote_workspace_suffix") else ""
        local_ws = str(Path(run["workspace"]).parent) if run.get("workspace") else ""
        observe_atk_logs(
            run.get("queue_route"),
            result,
            expected_workspace=expected_ws,
            local_workspace=local_ws,
            retry=True,
        )
    except (ValueError, KeyError, OSError, RuntimeError, EOFError) as exc:
        result["atk_log_observation_error"] = str(exc)
    assess_delivery(run, result)
    result["task_timing"] = dict(preparation_started_at=run.get("preparation_started_at"),
                                 delivery_checked_at=now())
    try:
        save_session_snapshot(driver.store, tid, ctx)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
        result["trace_collection_error"] = str(exc)
    result = {**task["result"], **result, "session_outcome": outcome}
    result["session_user_messages"] = sum(m.get("type") == "user" for m in ctx)
    target = "task_succeeded"
    if result["delivery_status"] != "verified":
        target = "validation_failed" if outcome == "succeeded" else "execution_failed"
        result.update(failure_category="validation" if outcome == "succeeded" else "execution",
                      error=result.get("delivery_reason", "任务交付未通过核验"))
        run["reason"] = result["error"]
    return driver.complete_native(run, result, target=target)
