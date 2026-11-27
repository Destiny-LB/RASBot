"""Persistent orchestration for a single production Precision task."""
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from .evidence import comparison_count, focused_receipt, receipt_can_advance, workspace_job_hint, workspace_queue_evidence


def workspace_trace(workspace, result=None, active_route=None):
    """Project observed workspace and queue evidence into task stages."""
    result = result or {}
    trace = []

    def file_evidence(name):
        path = workspace / name
        try:
            if path.resolve() == path and path.is_file():
                stat = path.stat()
                birth = getattr(stat, "st_birthtime", stat.st_ctime if os.name == "nt" else None)
                created = datetime.fromtimestamp(birth, timezone.utc).isoformat() if birth is not None else None
                return dict(artifact=name, created=created)
        except OSError:
            pass
        return None

    def read_json(name):
        if file_evidence(name):
            try:
                return json.loads((workspace / name).read_bytes())
            except (OSError, ValueError):
                pass
        return None

    def stage(label, evidence, status="success"):
        trace.append(dict(label=label, stage_status=status, **evidence))

    suite = "01_generate/submission/test_suite.json"
    rules = read_json(suite)
    if isinstance(rules, list) and rules:
        stage("测试用例生成", dict(file_evidence(suite) or {}, case_count=len(rules)))
    analysis_name = "03_report/analysis.json"
    analysis_file = file_evidence(analysis_name)
    analysis = read_json(analysis_name)
    data = analysis if isinstance(analysis, dict) else {}
    receipts, locations, submissions = workspace_queue_evidence(workspace)
    for saved in result.get("queue_receipts", []):
        job = saved.get("job_id")
        if job:
            receipt = receipts.setdefault(job, {"job_id": job})
            focused = focused_receipt(receipt) or focused_receipt(saved)
            if receipt_can_advance(receipt.get("status"), saved.get("status")):
                receipt.update(saved)
            if focused:
                receipt["focused"] = True
    if active_route:
        from .ordinary_precision import queue_status
        live = {"jobs": [job for job, receipt in receipts.items()
                         if receipt.get("status") not in ("completed", "failed")]}
        hints = [workspace_job_hint(workspace)]
        evidence = data.get("evidence")
        if isinstance(evidence, dict) and isinstance(evidence.get("job_ids"), list):
            hints.extend(evidence["job_ids"])
        for job in hints:
            if isinstance(job, str) and job not in receipts and job not in live["jobs"]:
                live["jobs"].append(job)
        try:
            queue_status(active_route, live)
            for update in live.get("queue_receipts", []):
                receipt = receipts.setdefault(update["job_id"], {})
                if receipt_can_advance(receipt.get("status"), update.get("status")):
                    receipt.update(update)
        except (OSError, EOFError, ValueError, RuntimeError, KeyError):
            pass
    for job, receipt in receipts.items():
        proof = (file_evidence(locations[job]) if job in locations else None) or analysis_file or {"created": None}
        focused = focused_receipt(receipt)
        prefix = "聚焦诊断" if focused else "真机"
        def queue_time(key):
            value = receipt.get(key)
            try:
                stamp = datetime.fromisoformat(value)
                if stamp.tzinfo is not None:
                    return dict(created=stamp.astimezone(timezone.utc).isoformat())
            except (TypeError, ValueError):
                pass
            return proof
        submitted = file_evidence(submissions[job]) if job in submissions else None
        stage(prefix + "作业提交", submitted or queue_time("submitted_at"))
        status = receipt.get("status")
        if status == "running":
            stage(prefix + "执行中", queue_time("started_at"), "running")
        if status in ("completed", "failed"):
            failed = status == "failed"
            stage(prefix + "执行" + ("失败" if failed else "成功"),
                  queue_time("finished_at"), "failure" if failed else "success")

    count = result.get("comparison_count")
    if count is None:
        count = comparison_count(data)
    if count is not None:
        stage("逐例精度比较" if count else "逐例精度比较 · 无有效结果",
              dict(analysis_file or {}, comparison_count=count), "success" if count else "unavailable")
    if analysis_file and not isinstance(analysis, dict):
        stage("精度分析结果解析 · 失败", analysis_file, "failure")
    for name in ("03_report/precision_fault_report.html", "03_report/precision_fault_report.md"):
        evidence = file_evidence(name)
        if evidence:
            stage("测试报告生成", evidence)
            break
    else:
        if result.get("failure_category") == "缺少测试报告":
            stage("测试报告生成 · 缺少报告", {"created": None}, "failure")
    return trace


class PrecisionWorkflows:
    def __init__(self,runtime,engine):
        self.runtime,self.engine,self.store=runtime,engine,runtime.store
        self.workers={}

    def stop(self, identity, *, from_evolution=False):
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT t.state,w.body,w.active FROM tasks t JOIN precision_workflows w "
                            "ON w.task_id=t.id WHERE t.id=?", (identity,)).fetchone()
            if not row:
                raise ValueError("找不到精度任务")
            run = json.loads(row["body"])
            if run.get("evolution_trial") and not from_evolution:
                raise ValueError("请在演进轮次中停止试验")
            state = row["state"]
            if state in ("cancelled", "stopping"):
                return {"state": state}
            if not row["active"] or state not in ("queued", "engine_running", "engine_unknown"):
                raise ValueError("任务已经结束")
            queued = state == "queued"
            target = "cancelled" if queued else "stopping"
            run.update(state="inconclusive" if queued else "stopping", reason="用户请求停止任务")
            c.execute("UPDATE tasks SET state=? WHERE id=?", (target, identity))
            c.execute("UPDATE precision_workflows SET active=?,body=? WHERE task_id=?",
                      (not queued, json.dumps(run), identity))
            self.store.event(c, identity, "state."+target, {})
            return {"state": target}

    def reconcile_stop(self, run):
        from .ordinary_precision import stop_execution
        task = self.store.get(run["id"])
        try:
            stopped = stop_execution(self, run, task)
            run.pop("stop_error", None)
        except Exception as exc:
            run["stop_error"] = str(exc)
            stopped = False
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if stopped:
                run.update(state="inconclusive", reason="任务已停止")
                c.execute("UPDATE tasks SET state='cancelled' WHERE id=? AND state='stopping'", (run["id"],))
                self.store.event(c, run["id"], "state.cancelled", {})
            c.execute("UPDATE precision_workflows SET active=?,body=? WHERE task_id=?",
                      (not stopped, json.dumps(run), run["id"]))

    def save(self,run,event=None):
        with self.store.connect() as c:
            active=run['state'] not in ('completed','inconclusive')
            updated = c.execute("UPDATE precision_workflows SET active=?,body=? WHERE task_id=? AND active=1 "
                                "AND EXISTS (SELECT 1 FROM tasks WHERE id=task_id AND state!='stopping')",
                                (active,json.dumps(run),run['id']))
            if event and updated.rowcount:
                self.store.event(c,run['id'],'workflow.'+run['state'],{'detail':event})
        return run

    def complete_native(self, run, result, succeeded=True):
        tid = run["id"]
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            workflow = c.execute("SELECT active,body FROM precision_workflows WHERE task_id=?", (tid,)).fetchone()
            if not workflow["active"]:
                return json.loads(workflow["body"])
            if c.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "stopping":
                return json.loads(workflow["body"])
            target = "completed" if succeeded else "engine_failed"
            updated = c.execute("UPDATE tasks SET state=?,result=? WHERE id=? AND state='engine_running'",
                                (target, json.dumps(result, ensure_ascii=False), tid))
            if updated.rowcount:
                self.store.event(c, tid, "state."+target, result)
                run.update(state="completed" if succeeded else "inconclusive")
                detail = result.get("collection", "Native report and hardware job receipts verified")
            else:
                state = c.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()[0]
                detail = "Native collection finished after task reached " + state
                run.update(state="inconclusive", reason=detail)
            c.execute("UPDATE precision_workflows SET active=0,body=? WHERE task_id=?",
                      (json.dumps(run), tid))
            self.store.event(c, tid, "workflow." + run["state"], {"detail": detail})
        return run

    def detail(self,identity):
        with self.store.connect() as c:
            row=c.execute('SELECT w.body,t.result,w.active FROM precision_workflows w JOIN tasks t ON t.id=w.task_id WHERE w.task_id=?',(identity,)).fetchone()
        if row:
            record=json.loads(row[0])
            trial=record['trials'][0]
            if record.get('workspace'):
                workspace = Path(record['workspace'])
                if workspace.parent == self.store.root / 'runs' / identity / 'workspace':
                    record['workspace_trace'] = workspace_trace(workspace, json.loads(row['result']),
                                                              record.get("queue_route") if row["active"] else None)
            if trial.get('report_path'):
                html = Path(trial['report_path']).with_name('precision_fault_report.html')
                if html.resolve() == html and html.is_file():
                    record['report_url'] = f'/reports/{identity}/precision_fault_report.html'
                report=Path(trial['report_path']).with_name('precision_fault_report.md')
                if report.resolve() == report and report.is_file():
                    record['report']=report.read_text(encoding='utf8')
            return record

    def tick_all(self):
        with self.store.connect() as c:
            runs=[json.loads(row[0]) for row in c.execute('SELECT body FROM precision_workflows WHERE active=1')]
        for run in runs:
            worker=self.workers.get(run['id'])
            if worker and worker.is_alive(): continue
            worker=threading.Thread(target=self.advance_once,args=(run,),daemon=True)
            self.workers[run['id']]=worker
            worker.start()
        self.workers={key:w for key,w in self.workers.items() if w.is_alive()}

    def advance_once(self,run):
        if run["state"] == "stopping":
            return self.reconcile_stop(run)
        if self.store.get(run["id"])["state"] in ("stopping", "cancelled"):
            return
        from .ordinary_precision import tick
        try:
            tick(self, run)
        except Exception as exc:
            task=self.store.get(run['id'])
            if task['state'] == 'stopping':
                return
            if task['state']!='cancelled':
                self.store.transition(task['id'],task['state'],'engine_failed',dict(task['result'],error=str(exc),failure_category='工作流异常'))
            run.update(state='inconclusive',reason=str(exc))
            self.save(run,str(exc))
