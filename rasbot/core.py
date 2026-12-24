"""Transactional state and immutable version registry; standard-library only."""
import json
import logging
import os
import re
import shutil
import sqlite3
import stat
import sys
import threading
import uuid
from contextlib import contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path

from .task_management.states import TASK_STATES

logger = logging.getLogger(__name__)


def now():
    return datetime.now(timezone.utc).isoformat()


def check_session_workspace(root, directory):
    """Only dedicated session directories may receive workspace permissions."""
    relative = directory.relative_to(root).as_posix()
    identity = r'[0-9a-f]{32}'
    if (not re.fullmatch(fr'runs/{identity}/execution|evolution/{identity}/reviews/{identity}', relative)
            or not directory.is_dir() or directory.resolve(strict=True) != directory):
        raise ValueError("执行引擎权限准备需要平台所属的独立会话目录")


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


def _retry_readonly_removal(operation, path, error):
    if isinstance(error, tuple):  # Python 3.10–3.11 onerror
        error = error[1]
    if os.name == 'nt' and isinstance(error, PermissionError) and operation is os.unlink:
        info = os.lstat(path)
        if stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not (info.st_mode & stat.S_IWRITE):
            os.chmod(path, stat.S_IWRITE)
            operation(path)
            return
    raise error


def read_task(c, task):
    """Read a task and decode its events within the caller's SQLite transaction."""
    row = c.execute("SELECT t.*, json_extract(w.body,'$.state') AS workflow_state "
                    "FROM tasks t LEFT JOIN task_workflows w ON w.task_id=t.id WHERE t.id=?",
                    (task,)).fetchone()
    if not row:
        raise ValueError('Unknown task')
    result = dict(row)
    result['result'] = json.loads(result['result'])
    result['events'] = [dict(r) for r in c.execute('SELECT * FROM events WHERE task_id=? ORDER BY seq', (task,))]
    for event in result['events']:
        event['payload'] = json.loads(event['payload'])
    return result


class Store:
    def __init__(self, root):
        self.engine_lock = threading.RLock()
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.db = self.root / 'rasbot.db'
        with self.connect() as c:
            c.executescript('''
            CREATE TABLE IF NOT EXISTS versions(id TEXT PRIMARY KEY, parent TEXT,
                body TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS version_adoptions(
                seq INTEGER PRIMARY KEY, agent_id TEXT NOT NULL,
                previous TEXT NOT NULL REFERENCES versions(id), version TEXT NOT NULL REFERENCES versions(id),
                run_id TEXT NOT NULL REFERENCES version_evaluations(run_id), created TEXT NOT NULL,
                reverts INTEGER UNIQUE REFERENCES version_adoptions(seq));
            CREATE INDEX IF NOT EXISTS adoption_agent ON version_adoptions(agent_id,seq);
            CREATE TABLE IF NOT EXISTS version_evaluations(
                run_id TEXT PRIMARY KEY, agent_id TEXT NOT NULL, baseline TEXT NOT NULL REFERENCES versions(id),
                candidate TEXT NOT NULL REFERENCES versions(id), state TEXT NOT NULL, created TEXT NOT NULL,
                scorecard TEXT NOT NULL, evaluator_id TEXT);
            CREATE TABLE IF NOT EXISTS adopted_versions(domain TEXT PRIMARY KEY, version TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS evolution_runs(id TEXT PRIMARY KEY, body TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY, domain TEXT NOT NULL,
                slug TEXT NOT NULL, version TEXT NOT NULL REFERENCES versions(id),
                state TEXT NOT NULL, result TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS task_workflows(task_id TEXT PRIMARY KEY REFERENCES tasks(id) ON DELETE CASCADE, active INTEGER NOT NULL, body TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,
                payload TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS deleted_workspaces(name TEXT PRIMARY KEY);
            ''')
        from .version_management.registry import Registry
        self.versions = Registry(self)
        self._recover_workspace_deletions()

    def _purge_workspace(self, staged):
        # Keep the marker until the directory has been removed successfully.
        try:
            try:
                if sys.version_info >= (3, 12):
                    shutil.rmtree(staged, onexc=_retry_readonly_removal)
                else:
                    shutil.rmtree(staged, onerror=_retry_readonly_removal)
            except FileNotFoundError as error:
                if error.filename != str(staged):
                    raise
            with self.connect() as c:
                c.execute("DELETE FROM deleted_workspaces WHERE name=?", (staged.name,))
        except (OSError, sqlite3.Error) as error:
            logger.warning("工作目录将在下次启动时清理：%s", error)

    def _recover_workspace_deletions(self):
        locations = [('runs', 'tasks', '.deleting-'), ('evolution', 'evolution_runs', '.deleting-evolution-')]
        pending = []
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            committed = {row[0] for row in c.execute("SELECT name FROM deleted_workspaces")}
            for folder, table, prefix in locations:
                parent = self.root / folder
                if parent.resolve() != parent:
                    raise ValueError("工作目录指向了其他位置")
                pattern = re.compile(re.escape(prefix) + r'([0-9a-f]{32})-[0-9a-f]{32}')
                for name in committed:
                    staged = parent / name
                    if pattern.fullmatch(name) and staged.resolve() == staged:
                        pending.append(staged)
                for staged in parent.glob(prefix + '*'):
                    match = pattern.fullmatch(staged.name)
                    if not match or staged.name in committed or staged.resolve() != staged:
                        continue
                    # A crash before commit leaves the original record intact.
                    original = parent / match[1]
                    if not original.exists() and c.execute(f"SELECT 1 FROM {table} WHERE id=?", (match[1],)).fetchone():
                        _io_path(staged).rename(_io_path(original))
        for staged in pending:
            self._purge_workspace(_io_path(staged))

    def stage_workspace_deletion(self, db, directory):
        """Commit the record deletion only after its workspace has been moved aside."""
        if directory.resolve() != directory or not re.fullmatch(r'[0-9a-f]{32}', directory.name):
            raise ValueError("工作目录路径无效")
        path = _io_path(directory)
        if not path.exists():
            return None
        if not path.is_dir():
            raise ValueError("工作目录路径无效")
        prefix = '.deleting-evolution-' if directory.parent.name == 'evolution' else '.deleting-'
        staged = path.with_name(f"{prefix}{directory.name}-{uuid.uuid4().hex}")
        db.execute("INSERT INTO deleted_workspaces VALUES(?)", (staged.name,))
        try:
            path.rename(staged)
        except OSError as error:
            raise ValueError(f"无法移走工作目录：{error}") from error
        try:
            db.commit()
        except sqlite3.Error:
            staged.rename(path)
            raise
        return staged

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
        with self.connect() as c:
            return self.versions.register(c, body, parent)

    def create(self, domain, slug, version, request_id=None, *, workflow_record=None, check_binding=None, db=None):
        if not isinstance(domain, str) or not domain:
            raise ValueError('Agent identifier is required')
        if request_id is not None and (not isinstance(request_id, str) or len(request_id) != 32
                                       or any(ch not in '0123456789abcdef' for ch in request_id)):
            raise ValueError('Invalid creation request ID')
        identity = request_id or uuid.uuid4().hex
        with (self.connect() if db is None else nullcontext(db)) as c:
            if request_id:
                if not c.in_transaction:
                    c.execute('BEGIN IMMEDIATE')
                existing = c.execute('SELECT domain,slug,version FROM tasks WHERE id=?', (identity,)).fetchone()
                if existing:
                    if tuple(existing)[:2] != (domain, slug):
                        raise ValueError('Request already belongs to another task')
                    flow = c.execute("SELECT body FROM task_workflows WHERE task_id=?", (identity,)).fetchone()
                    if bool(flow) != (workflow_record is not None):
                        raise ValueError('Task workflow binding changed')
                    if check_binding and flow:
                        check_binding(existing[2], json.loads(flow[0]))
                    return identity
            binding = {'engine_id':self.selected_engine} if getattr(self,'selected_engine',None) else {}
            c.execute('INSERT INTO tasks VALUES(?,?,?,?,?,?,?)',
                      (identity, domain, slug, version, 'queued', json.dumps(binding), now()))
            if workflow_record is not None:
                c.execute('INSERT INTO task_workflows VALUES(?,1,?)',
                          (identity, json.dumps(workflow_record(identity))))
            self.event(c, identity, 'task.created', {'version': version})
        return identity

    def remember_task_session(self, identity, engine, endpoint, sid):
        """Keep session ownership even when creation finishes after the task."""
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("SELECT 1 FROM tasks WHERE id=?", (identity,)).fetchone():
                return False
            self.event(c, identity, 'session.created',
                       dict(engine_id=engine, engine_url=endpoint, session_id=sid))
        return True

    def delete_task(self, identity, client=None, *, resolve_client=None):
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{32}", identity):
            raise ValueError("无效的任务 ID")
        with self.connect() as c:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("SELECT state,result FROM tasks WHERE id=?", (identity,)).fetchone()
            if not row:
                raise ValueError("任务不存在")
            flow = c.execute("SELECT active,body FROM task_workflows WHERE task_id=?", (identity,)).fetchone()
            if row["state"] not in {"task_succeeded", "cancelled", "preparation_failed", "execution_failed", "validation_failed"} or (flow and flow["active"]):
                raise ValueError("任务仍在执行，请在任务结束后删除")
            if flow and json.loads(flow["body"]).get("evolution_trial"):
                raise ValueError("该任务是演进试验记录，仍属于对应的演进任务")
            if c.execute("SELECT 1 FROM evolution_runs WHERE instr(body, ?) LIMIT 1", (json.dumps(identity),)).fetchone():
                raise ValueError("有演进记录引用此任务")
            directory = self.root / "runs" / identity
            if directory.resolve() != directory:
                raise ValueError("任务目录指向了其他位置")
            path = _io_path(directory)
            result = json.loads(row["result"])
            sessions = {tuple(row) for row in c.execute(
                "SELECT json_extract(payload,'$.engine_id'), json_extract(payload,'$.engine_url'), "
                "json_extract(payload,'$.session_id') FROM events WHERE task_id=? AND kind='session.created'",
                (identity,))}
            if result.get("session_id"):
                sessions.add((result.get("engine_id"), result.get("engine_url"), result["session_id"]))
            if flow:
                workflow = json.loads(flow["body"])
                owner = workflow.get("engine_id")
                sessions.update((owner, workflow.get("engine_url"), trial["session_id"])
                                for trial in workflow.get("trials", []) if trial.get("session_id"))
            closed = []
            for owner, endpoint, sid in sessions:
                bound = resolve_client(endpoint, owner) if resolve_client else client
                if not owner or not endpoint or bound is None or bound.engine_id != owner or bound.url != endpoint:
                    raise ValueError('请连接创建任务会话的执行引擎后重试')
                bound.close_session(sid)
                closed.append((bound,sid))
            staged = None
            c.execute("DELETE FROM events WHERE task_id=?", (identity,))
            c.execute("DELETE FROM tasks WHERE id=?", (identity,))
            if path.exists():
                for bound in dict.fromkeys(client for client, _ in closed):
                    release = getattr(bound, 'release_workspace', None)
                    if release:
                        release(directory)
                staged = self.stage_workspace_deletion(c, directory)
        if staged is not None:
            self._purge_workspace(staged)
        for bound,sid in closed:
            forget = getattr(bound, 'forget', None)
            if forget:
                forget(sid)
        return {"deleted": identity}

    def event(self, c, task, kind, payload):
        c.execute('INSERT INTO events(task_id,kind,payload,created) VALUES(?,?,?,?)',
                  (task, kind, json.dumps(payload, ensure_ascii=False), now()))

    def transition(self, task, expected, state, result):
        if state not in TASK_STATES:
            raise ValueError(f'Unregistered task state: {state!r}')
        with self.connect() as c:
            cur = c.execute('UPDATE tasks SET state=?,result=? WHERE id=? AND state=?',
                            (state, json.dumps(result, ensure_ascii=False), task, expected))
            if cur.rowcount != 1:
                return False
            self.event(c, task, 'state.' + state, result)
        return True

    def get(self, task):
        with self.connect() as c:
            return read_task(c, task)

    def snapshot(self):
        with self.connect() as c:
            c.execute('BEGIN')
            rows = c.execute("""SELECT t.*, json_extract(w.body, '$.evolution_trial') AS evolution_trial
                                FROM tasks t LEFT JOIN task_workflows w ON w.task_id=t.id
                                ORDER BY t.created DESC""")
            tasks = {r['id']: dict(r, evolution_trial=bool(r['evolution_trial']), evolution_links=[]) for r in rows}
            # Reused trials may belong to several runs, including runs other than their creator.
            for run_id, task_id, role in c.execute("""
                    SELECT r.id, json_extract(t.value,'$.task_id'), json_extract(t.value,'$.role')
                    FROM evolution_runs r, json_each(r.body,'$.trials') t
                    ORDER BY r.created DESC, r.id DESC"""):
                if task_id in tasks:
                    task = tasks[task_id]
                    task['evolution_trial'] = True
                    task['evolution_links'].append({'run_id': run_id, 'role': role})
            versions = c.execute("""SELECT id, json_extract(body, '$.agent_id') AS agent_id
                                    FROM versions ORDER BY created DESC""")
            return {'tasks': list(tasks.values()), 'versions': [dict(row) for row in versions]}
