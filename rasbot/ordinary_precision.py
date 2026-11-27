"""Start the versioned PrecisionTesting workflow in OpenCode and collect task evidence."""
import hashlib
import json
import os
import re
import shlex
import shutil
import sys
import subprocess
from pathlib import Path

from .preferences import apply_model
from .evidence import comparison_count, focused_receipt, receipt_can_advance, workspace_job_hint, workspace_queue_evidence


def _io_path(path):
    """Use extended Windows paths only inside filesystem operations."""
    if os.name != "nt":
        return path
    name = os.path.abspath(path)
    if name.startswith("\\\\?\\"):
        return Path(name)
    if name.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + name[2:])
    return Path("\\\\?\\" + name)


def _git_names(stream):
    pending = b""
    while chunk := stream.read(64 * 1024):
        *names, pending = (pending + chunk).split(b"\0")
        for name in names:
            yield name.decode("utf-8")
    if pending:
        raise ValueError("Incomplete git ls-files output")


def adopted_execution_tree(repo, root, files, slug, fixed_root=None):
    from .execution_package import materialize
    from .precision_package import CORE, validate_files
    validate_files(files)
    if not CORE.issubset(files):
        raise ValueError("采用版本缺少核心执行文件")
    # The complete snapshot is authoritative, including deletion of auxiliary files.
    destination = _io_path(root)
    materialize(destination, files)
    if fixed_root is None:
        copy_fixed_files(repo, destination, slug)
    else:
        frozen = _io_path(fixed_root)
        manifest = json.loads((frozen.parent / (slug + ".json")).read_bytes())
        for name, expected in manifest.items():
            source, target = frozen / name, destination / name
            if source.resolve() != source:
                raise ValueError("Unsupported fixed source link: " + name)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            if hashlib.sha256(target.read_bytes()).hexdigest() != expected:
                raise ValueError("Fixed execution source changed: " + name)
    return root


def copy_fixed_files(repo, destination, slug):
    from .precision_package import editable
    source_root = _io_path(repo)
    command = ["git", "-C", str(repo), "ls-files", "-co", "--exclude-standard", "--deduplicate", "-z"]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as git:
        with git.stdout as stream:
            for name in _git_names(stream):
                # Keep shared files directly under tasks/, and only this operator's subtree.
                if name.startswith("tasks/") and "/" in name[6:] and not name.startswith(f"tasks/{slug}/"):
                    continue
                if editable(name) or name.partition("/")[0] in {".runs", ".atk_queue", ".venv", ".venv-atk-queue"}:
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


def observe(run):
    trial = run["trials"][0]
    trial.pop("report_path", None)
    ws = Path(run["workspace"])
    report = ws / "03_report"
    result = {"workspace": str(ws), "collection": "未发现报告", "jobs": []}
    if ws.resolve().parent != Path(run["root"]) / "workspace" or report.resolve() != report:
        return result
    for name in ("precision_fault_report.html", "precision_fault_report.md"):
        src = report / name
        if src.is_file() and src.resolve() == src:
            result["collection"] = "已收集报告"
            trial["report_path"] = str(src)
            break
    analysis = report / "analysis.json"
    if analysis.is_file() and analysis.resolve() == analysis:
        try:
            data = json.loads(analysis.read_bytes())
            if not isinstance(data, dict):
                raise ValueError("analysis.json 顶层必须是 JSON 对象")
            jobs = data.get("evidence", {}).get("job_ids", [])
            if not isinstance(jobs, list) or not all(isinstance(job, str) for job in jobs):
                raise ValueError("evidence.job_ids 格式错误")
            result["jobs"] = jobs
            verdict = data.get("verdict", {})
            status = str(verdict.get("status", "")).lower()
            result["comparison_count"] = comparison_count(data)
            if result["comparison_count"] is None:
                raise ValueError("atk_observed.accuracy_pass 和 accuracy_false 必须均为非负整数")
            if result["comparison_count"] == 0:
                result["failure_category"] = "无有效精度比较"
            elif status == "blocked":
                result["failure_category"] = "精度比较受阻"
            if "failure_category" in result:
                result["error"] = verdict.get("summary") or result["failure_category"]
        except (ValueError, OSError, AttributeError, TypeError) as exc:
            result.update(failure_category="分析报告无法解析", error=str(exc))
    else:
        result["failure_category"] = "缺少可读取的 analysis.json"
    local, _, _ = workspace_queue_evidence(ws)
    result["jobs"].extend(job for job in local if job not in result["jobs"])
    if local:
        result["queue_receipts"] = list(local.values())
    job = workspace_job_hint(ws)
    if job and job not in result["jobs"]:
        result["jobs"].append(job)
    return result


def queue_status(config, result):
    ids = result.get("jobs") or []
    if not ids:
        return
    from .hardware import Queue
    commands = []
    for job in ids:
        if isinstance(job, str) and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", job):
            commands.append(f'for state in completed failed running jobs; do f=".atk_queue/$state/{job}.json"; '
                            'if test -f "$f"; then cat "$f"; echo; break; fi; done')
    if not commands:
        return
    raw = Queue(config).execute("; ".join(commands), timeout=15).decode()
    decoder = json.JSONDecoder()
    receipts = {r["job_id"]: r for r in result.get("queue_receipts", [])}
    while raw.strip():
        receipt, end = decoder.raw_decode(raw.lstrip())
        raw = raw.lstrip()[end:]
        if receipt.get("job_id") in ids:
            entry = receipts.setdefault(receipt["job_id"], {})
            if focused_receipt(receipt):
                entry["focused"] = True
            if not receipt_can_advance(entry.get("status"), receipt.get("status")):
                continue
            entry.update({k: receipt[k] for k in
                ("job_id", "status", "device_id", "started_at", "submitted_at", "finished_at", "cancel_reason", "result_reason", "test_suite_json") if k in receipt})
    result["queue_receipts"] = list(receipts.values())


def classify_execution(run, result, outcome):
    category = result.get("failure_category")
    error = result.get("error")
    if not category and outcome != "succeeded":
        category, error = "OpenCode 会话失败", f"OpenCode 会话结果：{outcome}"
    if not category and not run["trials"][0].get("report_path"):
        category = error = "缺少测试报告"
    formal_completed = False
    for receipt in result.get("queue_receipts", []):
        status = receipt.get("status")
        if focused_receipt(receipt):
            if status == "failed":
                result.setdefault("diagnostic_failures", []).append(receipt["job_id"])
        elif status == "failed":
            category, error = "真机作业失败", receipt.get("result_reason") or "正式作业回执为 failed"
        elif status == "completed" and receipt.get("job_id"):
            formal_completed = True
    if not category and not formal_completed:
        category = "缺少正式 ATK 作业完成回执"
    if category:
        result.update(failure_category=category, error=error or category)


def hardware_context(cfg):
    return (f'通过队列节点 {cfg["queue_role"]} 在 {cfg["root"]} 下提交、跟踪作业并取回回执。ATK submit 使用 --server {cfg["server"]}。'
            f'PowerShell 远端命令入口：& "{sys.executable}" "{Path(__file__).with_name("ssh_command.py")}" '
            f'"{cfg["bridge"]}" {cfg["queue_role"]} "COMMAND"。用 --stdin 传入文件字节，标准输出可取回文件。'
            '跳板机和 GPU 可分别使用 jump 和 gpu。每个任务使用独立远端工作区，保留真实作业 ID。')


def pending_shells(context):
    started, finished = set(), set()
    for message in context:
        meta = message.get("metadata", {})
        if message.get("type") == "synthetic" and meta.get("source") == "shell":
            if meta.get("state") in {"completed", "failed", "cancelled", "killed", "error"}:
                finished.add(meta.get("shellID"))
        if message.get("type") == "assistant":
            for part in message.get("content", []):
                if part.get("type") == "tool" and part.get("name") == "shell":
                    shell = part.get("state", {}).get("metadata", {})
                    if shell.get("status") == "running" and shell.get("shellID"):
                        started.add(shell["shellID"])
    return started - finished


# Run on the queue host. Only cancel jobs linked to this task's private workspace.
_CANCEL_ACTIVE = """
import json, re, subprocess, sys
from pathlib import Path
identity, local_workspace = sys.argv[1:]
active = []
for folder in ("jobs", "running"):
    for path in (Path(".atk_queue") / folder).glob("*.json"):
        try:
            job = json.loads(path.read_bytes())
        except FileNotFoundError:
            continue
        name = job.get("job_id", "")
        workspace = Path(job.get("workspace") or ".")
        owned = identity in str(workspace) or identity in name
        if not owned and Path(".runs").resolve() in workspace.resolve().parents:
            try:
                origin = json.loads((workspace / ".workspace_origin.json").read_bytes())
                owned = identity in str(origin.get("source_dir", "")) or (
                    local_workspace and origin.get("workspace_root") == local_workspace)
            except (OSError, ValueError):
                pass
        if owned and re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name):
            active.append(name)
            if job.get("lifecycle_state") != "cancel_requested":
                subprocess.run(["atk-queue", "cancel", "--queue-dir", ".atk_queue", name],
                               check=True, stdout=sys.stderr)
print(json.dumps(active))
"""


def stop_execution(driver, run, task):
    client = driver.engine.client
    sid = task["result"]["session_id"]
    if client.url != task["result"]["engine_url"]:
        raise ValueError("等待原 OpenCode 引擎连接")
    session = client.session_path(sid)
    ctx = client.request("GET", session + "/context")["data"]
    last = ctx[-1] if ctx else {}
    quiet = last.get("type") == "idle"
    if not quiet and ("interrupt_marker" not in run or run["interrupt_marker"] != last.get("id")):
        client.request("POST", session + "/interrupt", {})
        run["interrupt_marker"] = last.get("id")
    from .hardware import QUEUE_PATH, Queue
    config = run["queue_route"]
    command = QUEUE_PATH + " " + shlex.join(["python3", "-c", _CANCEL_ACTIVE, run["id"],
                          str(Path(run["workspace"]).parent)])
    active = json.loads(Queue(config).execute(command))
    if active:
        return False
    return (quiet or not ctx) and not pending_shells(ctx)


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
        with driver.store.connect() as c:
            row = c.execute("SELECT body FROM versions WHERE id=?", (task["version"],)).fetchone()
        body = json.loads(row[0])
        fixed_root = None
        if run.get("evolution_trial"):
            from .native_precision import trial_inputs
            fixed_root = trial_inputs(driver.store, run, trial["slug"])
        repo = adopted_execution_tree(repo, Path(run["root"]) / "execution", body["execution_files"], trial["slug"], fixed_root)
        run["execution_directory"] = str(repo)
        workspace = prepare_workspace(repo, run)
        run.update(state="opening_session", workspace=str(workspace), engine_url=client.url)
        from .hardware import require_config
        run["queue_route"] = require_config(driver.store)
        environment = hardware_context(run["queue_route"])
        context = [f"本次已创建的 WORKSPACE_DIR：{workspace}。复用该目录。", environment]
        if body.get("agent_instructions"):
            context.append(body["agent_instructions"])
        if fixed_root is not None:
            from .native_precision import trial_prompt
            context.append(trial_prompt(run))
        context_text = "\n\n".join(context)
        (Path(run["root"]) / "task-context.md").write_text(context_text, encoding="utf8")
        run["context_sha256"] = hashlib.sha256(context_text.encode()).hexdigest()
        prompt = (f"针对 tasks/{trial['slug']}，按 openskill 从 Step 1 开始生成测试用例，自动完成测试并分析。"
                  "本次工作区和运行配置见 ../task-context.md，请先读取。")
        run["prompt_sha256"] = hashlib.sha256(prompt.encode()).hexdigest()
        driver.save(run)
        sid = client.request("POST", "/api/session", {"title": "PrecisionTesting " + tid,
                             "location": {"directory": str(repo)}})["data"]["id"]
        trial["session_id"] = sid
        path = client.session_path(sid)
        if run.get("evolution_trial"):
            client.request("POST", path + "/model", {"model": run["model"]})
        else:
            apply_model(driver.store, client, sid)
        if not driver.store.transition(tid, "queued", "engine_running",
                                      {"session_id": sid, "engine_url": client.url, "native_workspace": str(repo)}):
            return
        run["state"] = "submission_unknown"
        driver.save(run)
        try:
            client.request("POST", path + "/prompt", {"text": prompt})
        except (RuntimeError, OSError):
            return
        run["state"] = "session_running"
        return driver.save(run)
    if run["state"] == "opening_session":
        raise ValueError("Session creation interrupted before binding")
    if run["engine_url"] != client.url:
        raise ValueError("Task bound to a different OpenCode engine")
    try:
        ctx = client.request("GET", client.session_path(trial["session_id"]) + "/context")["data"]
    except (RuntimeError, OSError):
        return
    if not ctx or ctx[-1].get("type") != "idle":
        return
    if run["state"] == "submission_unknown" and not any(m.get("type") == "user" for m in ctx):
        return
    outcome = ctx[-1].get("outcome")
    if outcome == "succeeded" and pending_shells(ctx):
        if run["state"] != "waiting_background":
            run.update(state="waiting_background", reason="等待 OpenCode 后台命令结束")
            driver.save(run)
        return
    if run["state"] == "waiting_background":
        run.pop("reason", None)
    try:
        result = observe(run)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        result = {"collection": "收集失败：" + str(exc), "failure_category": "工作流异常", "error": str(exc)}
    try:
        queue_status(run["queue_route"], result)
    except (ValueError, KeyError, OSError, RuntimeError, EOFError) as exc:
        result["queue_observation_error"] = str(exc)
    classify_execution(run, result, outcome)
    try:
        driver.engine.panel_view(tid)
    except (OSError, RuntimeError, ValueError, KeyError) as exc:
        result["trace_collection_error"] = str(exc)
    result = {**task["result"], **result, "session_outcome": outcome}
    if run.get("evolution_trial") and sum(m.get("type") == "user" for m in ctx) > 1:
        result["evaluation_error"] = "演进试验存在额外的用户消息"
    elif run.get("evolution_trial") and outcome == "succeeded" and not result.get("error"):
        from .native_precision import evaluate_trial
        try:
            result.update(evaluate_trial(driver, run, trial))
        except (ValueError, KeyError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
            result["evaluation_error"] = str(exc)
    if result.get("error"):
        run["reason"] = result["error"]
    return driver.complete_native(run, result, succeeded=outcome=="succeeded" and not result.get("error"))
