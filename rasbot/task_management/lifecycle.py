"""Persist and advance domain task runs."""
import threading
import json


class TaskRunLifecycle:
    domain: str

    def execute(self, run):
        raise NotImplementedError

    def stop_execution(self, run, task):
        raise NotImplementedError

    def __init__(self,runtime,engine):
        self.runtime,self.engine,self.store=runtime,engine,runtime.store
        self.workers={}

    def stop(self, identity, *, from_evolution=False):
        with self.store.engine_lock, self.store.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT t.state,w.body,w.active FROM tasks t JOIN task_workflows w "
                            "ON w.task_id=t.id WHERE t.domain=? AND t.id=?", (self.domain, identity)).fetchone()
            if not row:
                raise ValueError("找不到任务")
            run = json.loads(row["body"])
            if run.get("evolution_trial") and not from_evolution:
                raise ValueError("请在演进任务中停止试验")
            state = row["state"]
            if state in ("cancelled", "stopping"):
                return {"state": state}
            if not row["active"] or state not in ("queued", "engine_running", "validating"):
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
        task = self.store.get(run["id"])
        try:
            stopped = self.stop_execution(run, task)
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
            updated = c.execute(
                "UPDATE task_workflows SET active=?,body=? WHERE task_id=? AND active=1 "
                "AND EXISTS (SELECT 1 FROM tasks WHERE id=task_id AND state IN ('queued','engine_running','validating'))",
                (active, json.dumps(run), run['id']))
        return run if updated.rowcount else None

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

    def tick_all(self):
        # A worker alive before the snapshot owns its task for this entire tick.
        self.workers = {key: w for key, w in self.workers.items() if w.is_alive()}
        with self.store.connect() as c:
            runs = [json.loads(row[0]) for row in c.execute(
                "SELECT w.body FROM task_workflows w JOIN tasks t ON t.id=w.task_id "
                "WHERE w.active=1 AND t.domain=?", (self.domain,))]
        for run in runs:
            if run['id'] in self.workers:
                continue
            worker=threading.Thread(target=self.advance_once,args=(run,),daemon=True)
            self.workers[run['id']]=worker
            worker.start()

    def advance_once(self,run):
        state = self.store.get(run["id"])["state"]
        if run["state"] == "stopping":
            if state == "stopping":
                return self.reconcile_stop(run)
            return
        if state not in ("queued", "engine_running", "validating"):
            return
        try:
            self.execute(run)
        except Exception as exc:
            with self.store.connect() as c:
                c.execute("BEGIN IMMEDIATE")
                task = c.execute("SELECT result FROM tasks WHERE id=? AND state IN "
                                 "('queued','engine_running','validating')", (run['id'],)).fetchone()
                if not task:
                    return
                result = dict(json.loads(task[0]), error=str(exc), failure_category='工作流异常')
                c.execute("UPDATE tasks SET state='execution_failed',result=? WHERE id=?", (json.dumps(result), run['id']))
                self.store.event(c, run['id'], 'state.execution_failed', result)
                run.update(state='inconclusive', reason=str(exc))
                c.execute("UPDATE task_workflows SET active=0,body=? WHERE task_id=?", (json.dumps(run), run['id']))
