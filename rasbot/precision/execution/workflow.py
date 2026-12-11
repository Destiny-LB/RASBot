"""Persistent orchestration for a single production Precision task."""
import json
import os
from rasbot.task_management.lifecycle import TaskRunLifecycle
from dataclasses import asdict, dataclass
from .inputs import PrecisionExecutionInputs, remote_workspace
from datetime import datetime, timezone
from pathlib import Path

from .evidence import PRIMARY_REPORT_PATHS, comparison_count, receipt_can_advance, workspace_job_hint, workspace_queue_evidence


def create_workflow(store, domain, slug, version, *, request_id=None, workflow_model=None,
                    execution_inputs: PrecisionExecutionInputs | None = None, evolution_trial=False, experiment_id=None):
    if execution_inputs is not None and not isinstance(execution_inputs, PrecisionExecutionInputs):
        raise ValueError("Invalid precision execution inputs")
    inputs = asdict(execution_inputs) if execution_inputs is not None else {}

    def initial(identity):
        record = dict(id=identity, state='generation', root=str(store.root / 'runs' / identity),
                      harness=version, trials=[dict(task_id=identity, role='harness', slug=slug)],
                      evolution_trial=evolution_trial,
                      remote_workspace_suffix=f".runs/rasbot-{identity}")
        if experiment_id is not None:
            record['experiment_id'] = experiment_id
        if workflow_model is not None:
            record['model'] = workflow_model
        record.update(inputs)
        return record

    def check_binding(existing_version, record):
        if evolution_trial or record.get('evolution_trial'):
            if (existing_version != version or record.get('evolution_trial') != evolution_trial
                    or record.get('model') != workflow_model or record.get('experiment_id') != experiment_id
                    or any(record.get(key, '') != value for key, value in inputs.items())):
                raise ValueError('Evaluation task binding changed')

    return store.create(domain, slug, version, request_id=request_id,
                        workflow_record=initial, check_binding=check_binding)


@dataclass(frozen=True)
class PrecisionExecutionResult:
    finished: bool
    reason: str
    evidence: dict
    task: dict | None


def execution_result(store, identity):
    """Read the execution outcome without exposing the workflow state machine to evaluators."""
    with store.connect() as conn:
        row = conn.execute("SELECT w.body, t.version FROM task_workflows w JOIN tasks t ON t.id=w.task_id "
                           "WHERE t.domain='precision' AND t.id=?", (identity,)).fetchone()
    if row is None:
        return None
    record = json.loads(row["body"])
    finished = record["state"] in ("task_succeeded", "inconclusive")
    evidence = {}
    task = store.get(identity) if finished else None
    # A completed collection can supply raw evidence even if ordinary delivery checks failed.
    collected = (task and task["state"] in ("validation_failed", "execution_failed")
                 and task["result"].get("delivery_status") == "insufficient")
    assigned = (task and task["state"] in ("task_succeeded", "validation_failed", "execution_failed")
                and record.get("remote_workspace_suffix") and (record.get("queue_route") or {}).get("root"))
    if task and (assigned or (record["state"] == "task_succeeded" and task["state"] == "task_succeeded") or collected):
        evidence = {key: record[key] for key in ("workspace", "execution_directory", "fixed_inputs",
                                                 "queue_route") if key in record}
        evidence.update(id=identity, harness=row["version"])
        if record.get("remote_workspace_suffix") and (record.get("queue_route") or {}).get("root"):
            evidence["remote_workspace"] = remote_workspace(record)
    return PrecisionExecutionResult(finished, record.get("reason", ""),
                                    evidence, task)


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
        from .driver import queue_status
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

    log_count = (result.get("atk_log_observed") or {}).get("comparison_count")
    count = (comparison_count(data) if analysis_file else result.get("comparison_count")) or log_count
    if count:
        stage("已取得逐例比较记录", analysis_file or {}, "observed")
    for name in PRIMARY_REPORT_PATHS:
        evidence = file_evidence(name)
        if evidence:
            stage("测试报告已生成", evidence)
            break
    return trace


class PrecisionWorkflows(TaskRunLifecycle):
    domain = 'precision'

    def execute(self, run):
        from .driver import tick
        return tick(self, run)

    def stop_execution(self, run, task):
        from .driver import stop_execution
        return stop_execution(self, run, task)

    def _report_file(self, identity, workspace):
        if not workspace:
            return None
        ws = Path(workspace)
        if ws.parent != self.store.root / 'runs' / identity / 'workspace':
            return None
        for name in PRIMARY_REPORT_PATHS:
            path = ws / name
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
