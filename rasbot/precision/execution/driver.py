"""Start the versioned PrecisionTesting workflow in the selected engine and collect task evidence."""
import hashlib
import json
import re
import shutil
import sys
import subprocess
from pathlib import Path

from ..hardware import SSH_COMMAND, workspace_receipts
from ..hardware.atk_queue import hardware_ready, require_config
from ..hardware.submit_job import submissions_finished
from rasbot.engines.contract import PromptNotSent, owns_session, turn_receipt
from rasbot.core import _io_path, now
from rasbot.engines.models import apply_model
from rasbot.task_management.sessions import save_session_snapshot
from . import archive, provenance
from .inputs import remote_workspace
from .evidence import (PRIMARY_REPORT_PATHS, receipt_can_advance,
                       workspace_job_hint, workspace_queue_evidence)


def _git_names(stream):
    pending = b""
    while chunk := stream.read(64 * 1024):
        *names, pending = (pending + chunk).split(b"\0")
        for name in names:
            yield name.decode("utf-8")
    if pending:
        raise ValueError("Incomplete git ls-files output")


def adopted_execution_tree(repo, root, files, slug, fixed_root=None, *, source_paths=()):
    from rasbot.source_package import materialize
    from ..package import validate_files
    validate_files(files)
    # The complete snapshot is authoritative, including deletion of auxiliary files.
    destination = _io_path(root)
    owned = set(map(Path, source_paths)) | set(map(Path, files))
    materialize(destination, files)
    if fixed_root is None:
        copy_fixed_files(repo, destination, slug, candidate_names=owned)
    else:
        frozen = _io_path(fixed_root)
        manifest = json.loads((frozen.parent / (slug + ".json")).read_bytes())
        for name, expected in manifest.items():
            if Path(name) in owned: continue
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
    from ..package import WORKSPACE_DEFAULTS, is_initial_source, git_executable
    defaults = {f"tasks/{slug}/{name}" for name in WORKSPACE_DEFAULTS}
    candidate_names = set(map(Path, candidate_names))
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
                if Path(name) in candidate_names or is_initial_source(name) or name.partition("/")[0] in {".runs", ".atk_queue", ".venv", ".venv-atk-queue"}:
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
            try:
                if not src.read_bytes().strip():
                    continue
            except OSError:
                continue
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
            if not result["jobs"]:
                for job in _fallback_job_ids(data):
                    if job not in result["jobs"]:
                        result["jobs"].append(job)
            verdict = data.get("verdict")
            if isinstance(verdict, dict):
                status = str(verdict.get("status", "")).lower()
                label = None
                if status == "blocked":
                    label = "报告声明精度比较受阻"
                elif verdict.get("comparison_trustworthy") is False:
                    label = "报告声明精度比较结果不可核验"
                if label:
                    summary = str(verdict.get("summary") or "").strip()
                    result["report_notice"] = f"{label}：{summary}" if summary else label
                    if verdict.get("reason_code"):
                        result["report_reason_code"] = verdict["reason_code"]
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
            if receipt.get("focused") is True:
                entry["focused"] = True
            if not receipt_can_advance(entry.get("status"), receipt.get("status")):
                continue
            entry.update({k: receipt[k] for k in
                ("job_id", "status", "device_id", "started_at", "submitted_at", "finished_at", "cancel_reason", "result_reason", "test_suite_json", "workspace", "output_index", "result_exit_code") if k in receipt})
    result["queue_receipts"] = list(receipts.values())


def observe_atk_logs(config, result, *, expected_workspace, retry=False):
    """Discover all ATK receipts belonging to this task's workspace and verify task logs/xlsx."""
    if not isinstance(config, dict) or not all(config.get(k) for k in ("root", "queue_role", "bridge")):
        raise ValueError("缺少队列连接配置，无法读取 ATK 队列和真机日志")
    if not expected_workspace:
        raise ValueError("缺少当前任务的远端工作区绑定，无法核验 ATK 作业归属")
    from ..hardware import atk_log_summary
    from ..hardware.atk_queue import Queue, evidence_command
    # The isolated queue interpreter has no RASBot package installed.
    script = Path(workspace_receipts.__file__).read_bytes() + b"\n" + Path(atk_log_summary.__file__).read_bytes()
    script += f'\nprint(json.dumps(inspect_workspace(Path(".atk_queue"), expected_workspace={ascii(expected_workspace)})))\n'.encode()
    command = evidence_command()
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
    for field in ("damaged_receipts", "unassigned_receipts"):
        if outcome.get(field):
            result[field] = outcome[field]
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
    if not category and provenance.unfinished(receipts):
        category = "等待工作区全部 ATK 作业结束"
    for receipt in receipts:
        if receipt.get("status") == "failed":
            result.setdefault("failed_job_ids", []).append(receipt["job_id"])
    if not category and not run["trials"][0].get("report_path"):
        category = "缺少测试报告"
    if not category and not receipts:
        category = "缺少可核验的 ATK 执行回执"
    log_obs = result.get("atk_log_observed")
    if isinstance(log_obs, dict) and log_obs.get("status") == "verified":
        result["comparison_source"] = "atk_log"
        result["comparison_count"] = log_obs.get("comparison_count", 0)
        result["all_cases_compared"] = bool(log_obs.get("all_cases_compared"))
        if not category and (type(result["comparison_count"]) is not int or result["comparison_count"] < 1):
            category = "无有效精度比较"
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
                 "缺少可核验的 ATK 执行回执": "missing_execution_receipt",
                 "缺少可核验的 ATK 真机日志": "missing_atk_log"}
        result.setdefault("reason_code", codes.get(category, "delivery_invalid"))


def hardware_context(cfg):
    return (f'已连接的队列节点：{cfg["queue_role"]}；队列根目录：{cfg["root"]}；ATK 目标：--server {cfg["server"]}。'
            f'PowerShell 远端命令入口：& "{sys.executable}" "{SSH_COMMAND}" '
            f'"{cfg["bridge"]}" {cfg["queue_role"]} "COMMAND"。用 --stdin 传入文件字节，标准输出可取回文件。'
            f'远端工作区须与其他任务隔离。已连接的 SSH 角色：{"、".join(cfg["nodes"])}。')


def remember_active_jobs(run, active):
    # A damaged receipt may disappear from later scans while other jobs still run.
    seen = set(run.get("observed_active_ids", []))
    if not seen.issuperset(active):
        run["observed_active_ids"] = sorted(seen.union(active))
        return True
    return False


def receipt_problem(run, scan):
    """Never infer ownership for cancellation from a filename or a report."""
    damaged = set(scan.get("damaged_receipts", []))
    unknown = set(scan.get("unassigned_receipts", []))
    if unknown:
        known = set(run.get("observed_active_ids", []))
        if run.get("workspace"):
            workspace = Path(run["workspace"])
            known.update(workspace_queue_evidence(workspace)[0])
            known.add(workspace_job_hint(workspace))
        damaged.update(unknown & known)
    if damaged:
        return "本任务的 ATK 回执损坏，无法确认作业状态：" + "、".join(sorted(damaged))


def stop_session(driver, run, task):
    if task["result"].get("session_outcome") in ("succeeded", "failed", "interrupted"):
        return True
    client = driver.engine.client
    sid = task["result"]["session_id"]
    if not owns_session(client, task["result"]):
        raise ValueError("等待任务绑定的执行引擎连接")
    outcome, _ = client.observe_turn(sid)
    if outcome in ('succeeded', 'failed', 'interrupted'):
        return True
    reconnect = getattr(client, "connect", None)
    if callable(reconnect):
        reconnect()
    if run.get("close_uncertain_session"):
        # The intent was saved by the previous stop tick. Retrying close on a
        # locally closed session is safe, even after a restart or a queue error.
        client.close_session(sid)
        return True
    ctx = client.session_context(sid)
    receipt = turn_receipt(ctx)
    if receipt is not None:
        if receipt.get("outcome") == "unknown":
            run["close_uncertain_session"] = True
            return False
        return True
    if not ctx and outcome != "pending":
        return True
    marker = ctx[-1].get("id") if ctx else None
    if "interrupt_marker" not in run or run["interrupt_marker"] != marker:
        client.interrupt_session(sid)
        run["interrupt_marker"] = marker
    return False


def cancel_active_jobs(run):
    from ..hardware.atk_queue import Queue, evidence_command
    command = evidence_command("--cancel", remote_workspace(run))
    scan = json.loads(Queue(run["queue_route"]).execute(command, Path(workspace_receipts.__file__).read_bytes()))
    remember_active_jobs(run, scan["active"])
    problem = receipt_problem(run, scan)
    if problem:
        raise ValueError(problem)
    return scan["active"]


def stop_execution(driver, run, task):
    try:
        session_stopped = stop_session(driver, run, task)
    finally:
        # ATK may still be reachable while the execution engine is offline.
        try:
            submitted = submissions_finished(run)
        finally:
            # Even a failed seal must not prevent cancelling already visible jobs.
            active = cancel_active_jobs(run)
    return session_stopped and submitted and not active


def wait_for_queue(driver, run, reason, *, interrupted=False):
    if run.get("reason") != reason:
        run["reason"] = reason
        if interrupted and run.get("preparation_started_at"):
            run["timing_interrupted"] = True
        driver.save(run)


def tick(driver, run):
    repo = driver.runtime.repo
    tid = run["id"]
    task = driver.store.get(tid)
    if task["state"] not in ("queued", "engine_running", "validating"):
        return
    trial = run["trials"][0]
    ready = hardware_ready(driver.store)
    if task["state"] == "validating" and "checked_delivery" in run:
        if not ready:
            return wait_for_queue(driver, run, "等待恢复精度测试环境连接")
        return archive_delivery(driver, run)
    env = vars(driver.store).get("hardware_environment")
    connection_id = getattr(env, "connection_id", None)
    if not ready:
        wait_for_queue(driver, run, "等待恢复精度测试环境连接", interrupted=True)
    elif run.get("preparation_started_at") and run.get("connection_id") != connection_id:
        run["timing_interrupted"] = True
        run["connection_id"] = connection_id
        run.pop("reason", None)
        driver.save(run)
    if run["state"] == "generation":
        if task["state"] != "queued" or not ready:
            return
        run.pop("reason", None)
        try:
            run["queue_route"] = require_config(driver.store)
        except ValueError as exc:
            if not hardware_ready(driver.store) or isinstance(exc.__cause__, (ConnectionError, TimeoutError, EOFError)):
                return wait_for_queue(driver, run, "等待恢复精度测试环境连接", interrupted=True)
            raise
        run["connection_id"] = connection_id
        if "preparation_started_at" not in run:
            run["preparation_started_at"] = now()
            if not driver.save(run):
                return
        client = driver.engine.client
        bound = task['result'].get('engine_id')
        if bound and bound != client.engine_id:
            raise ValueError('无法连接任务绑定的执行引擎')
        body = driver.store.versions.load(task["version"])
        fixed_root = Path(run["fixed_inputs"]) if run.get("fixed_inputs") else None
        source_paths = driver.store.versions.source_paths(task["version"])
        repo = adopted_execution_tree(repo, Path(run["root"]) / "execution", body["execution_files"], trial["slug"], fixed_root,
                                      source_paths=source_paths)
        run["execution_directory"] = str(repo)
        if not fixed_root:
            try:
                run["source_hashes"] = archive.input_hashes(repo, trial["slug"], source_paths)
            except (OSError, ValueError) as exc:
                run["source_hash_error"] = str(exc)
        client.prepare_workspace(repo)
        workspace = prepare_workspace(repo, run)
        run.update(state="opening_session", workspace=str(workspace), engine_url=client.url, engine_id=client.engine_id)
        environment = hardware_context(run["queue_route"])
        context = [f"本次已创建的 WORKSPACE_DIR：{workspace}。复用该目录。", environment]
        assigned = remote_workspace(run)
        from ..hardware import submit_job
        def ps_arg(value):
            return "'" + str(value).replace("'", "''") + "'"
        submit_entry = " ".join(ps_arg(x) for x in (sys.executable, submit_job.__file__, run["root"]))
        context.append(f"本任务分配的远端工作区：{assigned}\n"
                       f"将本地 WORKSPACE_DIR 的内容直接同步到此目录，使配置位于 {assigned}/02_atk_run/atk_run_config.json。"
                       "打包时以 WORKSPACE_DIR 为相对路径起点。再次同步时保留远端 02_atk_run/atk_input/.rasbot-submissions/ 下的用例快照。\n"
                       "所有轮次均从本机 PowerShell 通过以下平台入口提交，取代 Harness 中的 atk-queue submit 示例。"
                       "入口自动绑定工作区和 server。按本轮实际用例路径和唯一作业 ID 替换参数：\n"
                       f"& {submit_entry} '02_atk_run/atk_input/test_suite.atk.json' --job-id 'JOB_ID'")
        context_text = "\n\n".join(context)
        (Path(run["root"]) / "task-context.md").write_text(context_text, encoding="utf8")
        run["context_sha256"] = hashlib.sha256(context_text.encode()).hexdigest()
        slug = trial["slug"]
        prompt = (f"请对 tasks/{slug} 下的算子执行精度测试。"
                  "本次工作区与运行配置见 ../task-context.md，提交 ATK 作业时优先遵循其中的平台提交入口。"
                  "请在本轮中跟进尚在运行的测试作业，等结果收齐并写好报告后再结束本轮；若任务已无法继续，请说明原因。")
        run["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
        if not driver.save(run):
            return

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
        # Serialize the last state check and dispatch with stop, without holding a DB transaction.
        with driver.store.engine_lock:
            if not driver.save(run):
                return
            try:
                client.send_prompt(sid, prompt)
            except PromptNotSent:
                raise
            except (RuntimeError, OSError):
                return
        run["state"] = "session_running"
        return driver.save(run)
    session = task["result"]
    if task["state"] != "validating":
        if run["state"] == "opening_session":
            raise ValueError("Session creation interrupted before binding")
        client = driver.engine.client
        if not owns_session(client, run):
            raise ValueError("Task bound to a different execution engine")
        try:
            ctx = client.session_context(trial["session_id"])
        except (RuntimeError, OSError):
            return
        receipt = turn_receipt(ctx)
        if not receipt:
            return
        users = sum(m.get("type") == "user" for m in ctx)
        outcome = receipt.get("outcome")
        if run["state"] == "submission_unknown" and (not users or outcome == "unknown"):
            return
        session = dict(session, session_outcome=outcome, session_user_messages=users)
        try:
            save_session_snapshot(driver.store, tid, ctx)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as exc:
            session["trace_collection_error"] = str(exc)
        # Commit the receipt with the state change. Validation can resume offline.
        if not driver.store.transition(tid, "engine_running", "validating", session):
            return
    outcome = session["session_outcome"]
    if not ready:
        return
    try:
        if not submissions_finished(run):
            return wait_for_queue(driver, run, "等待在途 ATK 提交结束")
    except (ValueError, OSError, RuntimeError, EOFError) as exc:
        return wait_for_queue(driver, run, "等待确认 ATK 提交状态：" + str(exc), interrupted=True)
    try:
        result = observe(run)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        result = {"collection": "收集失败：" + str(exc), "delivery_issue": "产物收集失败", "delivery_reason": str(exc)}
    try:
        queue_status(run["queue_route"], result, retry=True)
    except (ValueError, KeyError, OSError, RuntimeError, EOFError) as exc:
        result["queue_observation_error"] = str(exc)
    try:
        observe_atk_logs(run["queue_route"], result, expected_workspace=remote_workspace(run), retry=True)
    except (ValueError, KeyError, OSError, RuntimeError, EOFError) as exc:
        return wait_for_queue(driver, run, "等待读取 ATK 作业状态：" + str(exc), interrupted=True)
    receipts = result.get("queue_receipts", [])
    observed = {r["job_id"] for r in receipts}
    if provenance.unfinished(receipts):
        if remember_active_jobs(run, observed):
            run.pop("reason", None)
        return wait_for_queue(driver, run, "等待工作区全部 ATK 作业结束")
    problem = receipt_problem(run, result)
    missing = sorted(set(run.get("observed_active_ids", [])) - observed)
    if missing:
        result["missing_job_ids"] = missing
        result["jobs"] = sorted(observed.union(missing))
    run.pop("reason", None)
    if problem:
        result.update(delivery_issue=problem, delivery_reason=problem, reason_code="damaged_receipt")
    elif missing:
        problem = "已观察到的 ATK 作业缺少终态回执：" + "、".join(missing)
        result.update(delivery_issue=problem, delivery_reason=problem, reason_code="missing_execution_receipt")
    assess_delivery(run, result)
    result["task_timing"] = dict(preparation_started_at=run.get("preparation_started_at"),
                                 delivery_checked_at=now())
    if run.get("timing_interrupted"):
        result["task_timing"]["interrupted"] = True
    result = {**session, **result}
    target = "task_succeeded"
    if result["delivery_status"] != "verified":
        target = "validation_failed" if outcome == "succeeded" else "execution_failed"
        result.update(failure_category="validation" if outcome == "succeeded" else "execution",
                      error=result.get("delivery_reason", "任务交付未通过核验"))
        run["reason"] = result["error"]
    if problem:
        # A subset of receipts must never become eligible evidence for promotion.
        result["evidence_archive"] = dict(status="partial", reason=problem)
        return driver.complete_native(run, result, target=target)
    # Retrying collection after a disconnect must not reopen the delivery clock.
    run["checked_delivery"] = dict(result=result, target=target)
    if driver.save(run):
        return archive_delivery(driver, run)


def archive_delivery(driver, run):
    checked = run["checked_delivery"]
    result, target = checked["result"], checked["target"]
    try:
        result["evidence_archive"] = archive.retain(driver.store, run)
    except archive.PendingJobs as exc:
        # The job set changed. Recheck delivery, retaining both observations.
        run.pop("checked_delivery")
        remember_active_jobs(run, set(result.get("jobs", [])) | exc.job_ids)
        run["reason"] = str(exc)
        return driver.save(run)
    except archive.HardwareDisconnected as exc:
        return wait_for_queue(driver, run, str(exc))
    except Exception as exc:
        result["evidence_archive"] = dict(status="partial", reason=f"{type(exc).__name__}: {exc}")
    run.pop("checked_delivery")
    run.pop("observed_active_ids", None)
    run.pop("reason", None)
    if target != "task_succeeded":
        run["reason"] = result["error"]
    run.pop("source_hashes", None)
    return driver.complete_native(run, result, target=target)
