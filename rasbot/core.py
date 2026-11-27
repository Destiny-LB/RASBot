"""Transactional state and immutable version registry; standard-library only."""
import hashlib
import json
import re
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


class Store:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / 'rasbot.db'
        with self.connect() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS versions(id TEXT PRIMARY KEY, parent TEXT,
                body TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS champions(domain TEXT PRIMARY KEY, version TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, domain TEXT NOT NULL,
                slug TEXT NOT NULL, version TEXT NOT NULL REFERENCES versions(id),
                state TEXT NOT NULL, result TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS precision_workflows(task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE, active INTEGER NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,
                payload TEXT NOT NULL, created TEXT NOT NULL);
            ''')

    @contextmanager
    def connect(self):
        c = sqlite3.connect(self.db, timeout=10)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        try:
            with c:
                yield c
        finally:
            c.close()

    def version(self, body, parent=None):
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True)
        identity = hashlib.sha256((str(parent) + raw).encode()).hexdigest()[:20]
        with self.connect() as c:
            if parent and not c.execute('SELECT 1 FROM versions WHERE id=?', (parent,)).fetchone():
                raise ValueError('Unknown parent version')
            c.execute('INSERT OR IGNORE INTO versions VALUES(?,?,?,?)', (identity, parent, raw, now()))
        return identity

    def create(self, domain, slug, version, workflow=False, request_id=None, workflow_model=None, flexible_cases=False, evolution_trial=False, experiment_id=None):
        if not isinstance(domain, str) or not domain:
            raise ValueError('Agent identifier is required')
        if request_id is not None and (not isinstance(request_id, str) or len(request_id) != 32
                                       or any(ch not in '0123456789abcdef' for ch in request_id)):
            raise ValueError('Invalid creation request ID')
        identity = request_id or uuid.uuid4().hex
        with self.connect() as c:
            if request_id:
                c.execute('BEGIN IMMEDIATE')
                existing = c.execute('SELECT domain,slug,version FROM tasks WHERE id=?', (identity,)).fetchone()
                if existing:
                    if tuple(existing)[:2] != (domain, slug):
                        raise ValueError('Request already belongs to another task')
                    flow = c.execute("SELECT body FROM precision_workflows WHERE task_id=?", (identity,)).fetchone()
                    binding = json.loads(flow[0]) if flow else {}
                    if evolution_trial or binding.get("evolution_trial"):
                        if (existing[2] != version or binding.get("evolution_trial") != evolution_trial
                                or binding.get("model") != workflow_model or binding.get("experiment_id") != experiment_id
                                or binding.get("flexible_cases", False) != flexible_cases):
                            raise ValueError("Evaluation task binding changed")
                    return identity
            c.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?)',
                      (identity, domain, slug, version, 'queued', '{}', now()))
            if workflow:
                body=dict(id=identity, state='generation',root=str(self.root/'runs'/identity),
                          harness=version,trials=[dict(task_id=identity,role='harness',slug=slug)])
                body['evolution_trial'] = evolution_trial
                if experiment_id is not None:
                    body['experiment_id'] = experiment_id
                if flexible_cases:
                    body['flexible_cases'] = True
                if workflow_model is not None:
                    body['model'] = workflow_model
                c.execute('INSERT INTO precision_workflows VALUES(?,1,?)',(identity,json.dumps(body)))
            self.event(c, identity, 'task.created', {'version': version})
        return identity

    def delete_task(self, identity, client=None):
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}", identity):
            raise ValueError("无效的任务 ID")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT state,result FROM tasks WHERE id=?", (identity,)).fetchone()
            if not row:
                raise ValueError("任务不存在")
            flow = c.execute("SELECT active,body FROM precision_workflows WHERE task_id=?", (identity,)).fetchone()
            if row["state"] not in {"completed", "cancelled", "failed", "engine_failed", "validation_failed"} or (flow and flow["active"]):
                raise ValueError("任务仍在执行，请在任务结束后删除")
            if flow and json.loads(flow["body"]).get("evolution_trial"):
                raise ValueError("该任务是演进试验记录，仍属于对应的演进轮次")
            for table in ("evolution_runs", "campaigns", "experiences"):
                if c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    if c.execute(f"SELECT 1 FROM {table} WHERE instr(body, ?) LIMIT 1", (json.dumps(identity),)).fetchone():
                        raise ValueError("有演进记录引用此任务")
            directory = self.root / "runs" / identity
            if directory.resolve() != directory:
                raise ValueError("任务目录指向了其他位置")
            from .ordinary_precision import _io_path
            path = _io_path(directory)
            result = json.loads(row["result"])
            sessions = set()
            if result.get("session_id"):
                sessions.add((result.get("engine_url"), result["session_id"]))
            if flow:
                workflow = json.loads(flow["body"])
                sessions.update((workflow.get("engine_url"), trial["session_id"])
                                for trial in workflow.get("trials", []) if trial.get("session_id"))
            if sessions and (client is None or any(not url or url != client.url for url, _ in sessions)):
                raise ValueError("请连接创建任务会话的 OpenCode 服务后重试")
            for _, sid in sessions:
                client.request("DELETE", client.session_path(sid))
            if path.exists():
                try:
                    shutil.rmtree(path)
                except OSError as error:
                    raise ValueError("无法清理任务目录，请解除文件占用后重试") from error
            c.execute("DELETE FROM events WHERE task_id=?", (identity,))
            c.execute("DELETE FROM tasks WHERE id=?", (identity,))
        return {"deleted": identity}

    def event(self, c, task, kind, payload):
        c.execute('INSERT INTO events(task_id,kind,payload,created) VALUES(?,?,?,?)',
                  (task, kind, json.dumps(payload, ensure_ascii=False), now()))

    def transition(self, task, expected, state, result):
        with self.connect() as c:
            cur = c.execute('UPDATE tasks SET state=?,result=? WHERE id=? AND state=?',
                            (state, json.dumps(result, ensure_ascii=False), task, expected))
            if cur.rowcount != 1:
                return False
            self.event(c, task, 'state.' + state, result)
        return True

    def get(self, task):
        with self.connect() as c:
            row = c.execute('SELECT * FROM tasks WHERE id=?', (task,)).fetchone()
            if not row:
                raise ValueError('Unknown task')
            result = dict(row)
            result['result'] = json.loads(result['result'])
            result['events'] = [dict(r) for r in c.execute('SELECT * FROM events WHERE task_id=? ORDER BY seq', (task,))]
            for event in result['events']:
                event['payload'] = json.loads(event['payload'])
            return result

    def snapshot(self):
        with self.connect() as c:
            return {name: [dict(r) for r in c.execute('SELECT * FROM ' + name + ' ORDER BY created DESC')]
                    for name in ('tasks', 'versions')}
