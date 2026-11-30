"""Persistent orchestration for a single production Precision task."""
import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path

from .evidence import comparison_count, receipt_can_advance, workspace_job_hint, workspace_queue_evidence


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
        stage("测试用例已生成", file_evidence(suite) or {})
    analysis_name = "03_report/analysis.json"
    analysis_file = file_evidence(analysis_name)
    analysis = read_json(analysis_name)
    data = analysis if isinstance(analysis, dict) else {}
    receipts, locations, submissions = workspace_queue_evidence(workspace)
    for saved in result.get("queue_receipts", []):
        job = saved.get("job_id")
        if job:
            receipt = receipts.setdefault(job, {"job_id": job})
            if receipt_can_advance(receipt.get("status"), saved.get("status")):
                receipt.update(saved)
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
    # The task timeline shows hardware milestones once, irrespective of how the
    # Harness groups, repeats or diagnoses its cases.
    submissions_seen = []
    executions_seen = []
    for job, receipt in receipts.items():
        proof = (file_evidence(locations[job]) if job in locations else None) or analysis_file or {"created": None}
        def queue_time(key):
            try:
                stamp = datetime.fromisoformat(receipt.get(key))
                if stamp.tzinfo is not None:
                    return dict(created=stamp.astimezone(timezone.utc).isoformat())
            except (TypeError, ValueError):
                pass
            return proof
        submitted = file_evidence(submissions[job]) if job in submissions else None
        submissions_seen.append(submitted or queue_time("submitted_at"))
        if receipt.get("started_at") or receipt.get("status") in ("running", "completed", "failed"):
            executions_seen.append(queue_time("started_at"))

    for label, observations in (("真机作业已提交", submissions_seen), ("真机作业开始执行", executions_seen)):
        if observations:
            earliest = min(observations, key=lambda item: (not item.get("created"), item.get("created")))
            stage(label, earliest, "observed")

    count = comparison_count(data) if analysis_file else result.get("comparison_count")
    if count:
        stage("已取得逐例比较记录", analysis_file or {}, "observed")
    for name in ("03_report/precision_fault_report.html", "03_report/precision_fault_report.md"):
        evidence = file_evidence(name)
        if evidence:
            stage("测试报告已生成", evidence)
            break
    return trace


def create_workflow(store, domain, slug, version, *, request_id=None, workflow_model=None,
                    flexible_cases=False, evolution_trial=False, experiment_id=None):
    def initial(identity):
        record = dict(id=identity, state='generation', root=str(store.root / 'runs' / identity),
                      harness=version, trials=[dict(task_id=identity, role='harness', slug=slug)],
                      evolution_trial=evolution_trial)
        if experiment_id is not None:
            record['experiment_id'] = experiment_id
        if flexible_cases:
            record['flexible_cases'] = True
        if workflow_model is not None:
            record['model'] = workflow_model
        return record

    def check_binding(existing_version, record):
        if evolution_trial or record.get('evolution_trial'):
            if (existing_version != version or record.get('evolution_trial') != evolution_trial
                    or record.get('model') != workflow_model or record.get('experiment_id') != experiment_id
                    or record.get('flexible_cases', False) != flexible_cases):
                raise ValueError('Evaluation task binding changed')

    return store.create(domain, slug, version, request_id=request_id,
                        workflow_record=initial, check_binding=check_binding)


class PrecisionWorkflows:
    @staticmethod
    def panel_ready(task):
        return bool(task['result'].get('native_workspace') and task['result'].get('session_id'))

    def __init__(self,runtime,engine):
        self.runtime,self.engine,self.store=runtime,engine,runtime.store
        self.workers={}

    def stop(self, identity, *, from_evolution=False):
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT t.state,w.body,w.active FROM tasks t JOIN task_workflows w "
                            "ON w.task_id=t.id WHERE t.domain='precision' AND t.id=?", (identity,)).fetchone()
            if not row:
                raise ValueError("找不到精度任务")
            run = json.loads(row["body"])
            if run.get("evolution_trial") and not from_evolution:
                raise ValueError("请在演进轮次中停止试验")
            state = row["state"]
            if state in ("cancelled", "stopping"):
                return {"state": state}
            if not row["active"] or state not in ("queued", "engine_running", "engine_unknown", "validating"):
                raise ValueError("任务已经结束")
            queued = state == "queued"
            target = "cancelled" if queued else "stopping"
            run.update(state="inconclusive" if queued else "stopping", reason="用户请求停止任务")
            c.execute("UPDATE tasks SET state=? WHERE id=?", (target, identity))
            c.execute("UPDATE task_workflows SET active=?,body=? WHERE task_id=?",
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
            c.execute("UPDATE task_workflows SET active=?,body=? WHERE task_id=?",
                      (not stopped, json.dumps(run), run["id"]))

    def save(self,run):
        with self.store.connect() as c:
            active=run['state'] not in ('task_succeeded','inconclusive')
            c.execute("UPDATE task_workflows SET active=?,body=? WHERE task_id=? AND active=1 "
                                "AND EXISTS (SELECT 1 FROM tasks WHERE id=task_id AND state!='stopping')",
                                (active,json.dumps(run),run['id']))
        return run

    def complete_native(self, run, result, *, target):
        if target not in ("task_succeeded", "validation_failed", "execution_failed"):
            raise ValueError("Invalid task completion state")
        tid = run["id"]
        with self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            workflow = c.execute("SELECT active,body FROM task_workflows WHERE task_id=?", (tid,)).fetchone()
            if not workflow["active"]:
                return json.loads(workflow["body"])
            if c.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()[0] == "stopping":
                return json.loads(workflow["body"])
            updated = c.execute("UPDATE tasks SET state=?,result=? WHERE id=? AND state='validating'",
                                (target, json.dumps(result, ensure_ascii=False), tid))
            if updated.rowcount:
                self.store.event(c, tid, "state."+target, result)
                run.update(state="task_succeeded" if target == "task_succeeded" else "inconclusive")
            else:
                state = c.execute("SELECT state FROM tasks WHERE id=?", (tid,)).fetchone()[0]
                detail = "Native collection finished after task reached " + state
                run.update(state="inconclusive", reason=detail)
            c.execute("UPDATE task_workflows SET active=0,body=? WHERE task_id=?",
                      (json.dumps(run), tid))
        return run

    def _report_file(self, identity, workspace):
        if not workspace:
            return None
        ws = Path(workspace)
        if ws.parent != self.store.root / 'runs' / identity / 'workspace':
            return None
        for name in ('precision_fault_report.html', 'precision_fault_report.md'):
            path = ws / '03_report' / name
            if path.is_file() and path.resolve() == path:
                return path
        return None

    def report_location(self, identity):
        with self.store.connect() as c:
            row = c.execute("SELECT json_extract(w.body,'$.workspace') FROM task_workflows w "
                            "JOIN tasks t ON t.id=w.task_id WHERE t.domain='precision' AND t.id=?",
                            (identity,)).fetchone()
        report = self._report_file(identity, row[0]) if row else None
        if report:
            return report.parent, report.name

    def presentation_summary(self):
        with self.store.connect() as c:
            rows = c.execute("SELECT t.id, json_extract(w.body,'$.workspace'), "
                             "json_extract(t.result,'$.session_outcome') FROM tasks t "
                             "JOIN task_workflows w ON t.id=w.task_id WHERE t.domain='precision'").fetchall()
        summary = {}
        for identity, workspace, outcome in rows:
            report = self._report_file(identity, workspace)
            summary[identity] = dict(report_url=f'/reports/{identity}/{report.name}' if report else None,
                                     session_outcome=outcome)
        return summary

    def detail(self,identity):
        with self.store.connect() as c:
            row=c.execute('SELECT w.body,t.result,w.active FROM task_workflows w JOIN tasks t ON t.id=w.task_id WHERE t.domain="precision" AND w.task_id=?',(identity,)).fetchone()
        if row:
            record=json.loads(row[0])
            if record.get('workspace'):
                workspace = Path(record['workspace'])
                if workspace.parent == self.store.root / 'runs' / identity / 'workspace':
                    record['workspace_trace'] = workspace_trace(workspace, json.loads(row['result']),
                                                              record.get("queue_route") if row["active"] else None)
            report = self._report_file(identity, record.get('workspace'))
            if report:
                record['report_url'] = f'/reports/{identity}/{report.name}'
            return record

    def tick_all(self):
        with self.store.connect() as c:
            runs = [json.loads(row[0]) for row in c.execute(
                "SELECT w.body FROM task_workflows w JOIN tasks t ON t.id=w.task_id "
                "WHERE w.active=1 AND t.domain='precision'")]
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
                self.store.transition(task['id'],task['state'],'execution_failed',dict(task['result'],error=str(exc),failure_category='工作流异常'))
            run.update(state='inconclusive',reason=str(exc))
            self.save(run)
