"""Shared ACP sessions, progress journal, model selection and lifecycle."""
from contextlib import closing
import json
import sqlite3
import threading
import time
from pathlib import Path
from .acp_transport import RequestUnconfirmed
from .contract import PromptNotSent, PromptUnconfirmed, turn_receipt


def effort_option(response):
    return next((o for o in response.get('configOptions', [])
                 if o.get('category') == 'thought_level' and o.get('type') == 'select'), {})


def choices(option):
    return [{'value': item['value'], 'name': item.get('name', item['value'])}
            for group in option.get('options', []) for item in group.get('options', [group])]


class AcpClient:
    requested_mode = None

    def start_transport(self):
        raise NotImplementedError

    def prepare_execution_directory(self, directory):
        pass

    def __init__(self, root, instance):
        self.root = root
        self.url = self.engine_id + ':' + instance.resolve().as_posix()
        self.db = root / (self.engine_id + '-sessions.db')
        self.transport = None
        self.active = set()
        self.model_options = None
        self.efforts_by_model = {}
        self.start_lock = threading.Lock()
        self.release_lock = threading.Lock()
        self.receipt_lock = threading.Lock()
        self.pending_prompts = {}
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, cwd TEXT, closed INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS updates(seq INTEGER PRIMARY KEY, session TEXT, kind TEXT, body TEXT, received_ms INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS tool_policies(session TEXT PRIMARY KEY, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS pending_releases(endpoint TEXT, session TEXT, PRIMARY KEY(endpoint,session));
                CREATE INDEX IF NOT EXISTS session_updates ON updates(session,seq);""")

    def connect(self):
        with self.start_lock:
            if self.transport and self.transport.reader.is_alive() and self.transport.process.poll() is None:
                return
            self.transport = self.start_transport()
            self.active.clear()
            self.model_options = None
            self.efforts_by_model.clear()

    def stop(self):
        if self.transport:
            self.transport.close()

    def journal(self, sid, kind, body):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('INSERT INTO updates(session,kind,body,received_ms) VALUES(?,?,?,?)',
                       (sid, kind, json.dumps(body), time.time_ns() // 1_000_000))

    def notification(self, transport, msg):
        par = msg.get('params', {})
        sid = par.get('sessionId')
        if msg['method'] == 'session/update':
            u = par['update']
            if u.get('sessionUpdate') in ('agent_message_chunk','tool_call','tool_call_update'):
                self.journal(sid,'update',u)
        elif msg['method'] == 'session/request_permission':
            # Resolve on the ACP reader, including while a prompt is still running.
            with closing(sqlite3.connect(self.db)) as db:
                owned = db.execute('SELECT 1 FROM sessions WHERE id=? AND closed=0', (sid,)).fetchone()
            outcome = {'outcome': 'cancelled'}
            if owned:
                choices = {option['kind']: option['optionId'] for option in par.get('options', [])}
                permitted = self.tool_permitted(sid, par.get('toolCall', {}))
                option_id = (choices.get('allow_once') or choices.get('allow_always')) if permitted else (choices.get('reject_once') or choices.get('reject_always'))
                if option_id:
                    outcome = {'outcome': 'selected', 'optionId': option_id}
            transport.write({'id': msg['id'], 'result': {'outcome': outcome}})
            if owned:
                self.journal(sid, 'permission', {
                    'toolCallId': par.get('toolCall', {}).get('toolCallId'),
                    'requestId': msg['id'], **outcome,
                    **{k:par['toolCall'][k] for k in ('kind','locations') if k in par.get('toolCall', {})},
                })
        elif 'id' in msg:
            transport.write(dict(id=msg['id'],error=dict(code=-32601,message='Unsupported client method')))

    def set_tool_policy(self, sid, policy):
        with closing(sqlite3.connect(self.db)) as db, db:
            if policy is None:
                db.execute('DELETE FROM tool_policies WHERE session=?', (sid,))
                return
            db.execute('INSERT OR REPLACE INTO tool_policies VALUES(?,?)', (sid, json.dumps(policy)))

    def tool_permitted(self, sid, tool):
        with closing(sqlite3.connect(self.db)) as db:
            row = db.execute('SELECT body FROM tool_policies WHERE session=?', (sid,)).fetchone()
        if not row:
            return True
        policy = json.loads(row[0])
        if policy.get('mode') != 'read_only':
            return False
        if tool.get('kind') not in ('read', 'search'):
            return False
        roots = [Path(p).resolve() for p in policy.get('roots', [])]
        locations = tool.get('locations') or []
        # Unknown targets are denied rather than approving an arbitrary filesystem read.
        return bool(locations) and all(isinstance(item.get('path'), str)
            and Path(item['path']).is_absolute()
            and any(Path(item['path']).resolve().is_relative_to(root) for root in roots)
            for item in locations)

    def require_connection(self):
        if not self.transport or not self.transport.reader.is_alive() or self.transport.process.poll() is not None:
            raise RuntimeError('ACP 执行引擎未连接')

    def configure_session(self, sid, response):
        def mode_from(config):
            return next((o.get('currentValue') for o in config.get('configOptions', [])
                         if o.get('id') == 'mode'), None)

        mode = mode_from(response)
        if self.requested_mode and mode != self.requested_mode:
            updated = self.transport.call('session/set_config_option',
                {'sessionId': sid, 'configId': 'mode', 'value': self.requested_mode})
            mode = mode_from(updated)
            if mode != self.requested_mode:
                raise RuntimeError(f'{self.engine_id} 未确认会话模式 {self.requested_mode}')
        self.journal(sid, 'mode', {'mode': mode})

    def open_session(self, directory, *, on_created=None):
        self.require_connection()
        try:
            r = self.transport.call('session/new',dict(cwd=str(directory),mcpServers=[]))
        except RequestUnconfirmed as error:
            def record_late(future):
                if future.cancelled() or future.exception() is not None:
                    return
                response = future.result()
                sid = response['sessionId']
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute('INSERT OR IGNORE INTO sessions(id,cwd) VALUES(?,?)', (sid,str(directory)))
                self.active.add(sid)
                if on_created is None:
                    self.journal(sid, 'late_session', response)
                else:
                    # Deletion can hold the task database while waiting for an ACP
                    # reply. Transfer ownership off the reader so it can deliver replies.
                    threading.Thread(target=self.claim_session, args=(sid, on_created), daemon=True).start()
            error.future.add_done_callback(record_late)
            raise
        sid = r['sessionId']
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('INSERT INTO sessions(id,cwd) VALUES(?,?)',(sid,str(directory)))
        self.active.add(sid)
        if on_created is not None and not self.claim_session(sid, on_created):
            raise ValueError("Task no longer exists")
        try:
            self.configure_session(sid, r)
        except RequestUnconfirmed:
            if on_created is None:
                self.journal(sid, 'late_session', r)
            else:
                self.close_session(sid)
            raise
        except Exception:
            self.close_session(sid)
            raise
        self.model_options = next((v for v in r.get('configOptions',[]) if v.get('category')=='model' or v.get('id')=='model'),None)
        if self.model_options:
            self.efforts_by_model[self.model_options.get('currentValue')] = choices(effort_option(r))
        return sid

    def context(self, sid):
        messages = []
        parts = None
        tools = {}
        mode = {}
        with closing(sqlite3.connect(self.db)) as db, db:
            for seq,kind,raw,stamp in db.execute('SELECT seq,kind,body,received_ms FROM updates WHERE session=? ORDER BY seq',(sid,)):
                u = json.loads(raw)
                if kind == 'late_session':
                    continue
                if kind == 'mode':
                    mode = u
                    continue
                if kind == 'user' and mode:
                    u['metadata'] = {'sessionMode': mode['mode']}
                if kind in ('idle','user','gap'):
                    if kind == 'idle' and parts is not None and u.get('usage'):
                        messages[-1]['tokens'] = u['usage']
                    messages.append(dict(id=str(seq),type=kind,time={'created':stamp},**u))
                    parts = None
                    tools = {}
                    continue
                if parts is None:
                    parts = []
                    messages.append(dict(id=str(seq),type='assistant',time={'created':stamp},content=parts))
                if u.get('sessionUpdate')=='agent_message_chunk':
                    text = u.get('content',{}).get('text','')
                    if parts and parts[-1]['type']=='text':
                        parts[-1]['text'] += text
                    else:
                        parts.append(dict(type='text',text=text))
                else:
                    key = u.get('toolCallId')
                    if key not in tools:
                        tools[key] = dict(type='tool',toolCallId=key,state={})
                        parts.append(tools[key])
                    tool = tools[key]
                    tool['time'] = {'updated': stamp}
                    if kind == 'permission':
                        for field in ('kind','locations'):
                            if field in u: tool['state'][field] = u[field]
                        tool['state'].setdefault('permissions', []).append(u)
                        continue
                    if 'title' in u:
                        tool['name'] = u['title']
                    for field in ('status','content','rawOutput','kind','locations'):
                        if field in u:
                            tool['state'][field] = u[field]
        return messages

    def session(self,sid):
        with closing(sqlite3.connect(self.db)) as db, db:
            row = db.execute('SELECT cwd,closed FROM sessions WHERE id=?',(sid,)).fetchone()
        if not row:
            raise ValueError('ACP 会话不属于当前平台')
        return row

    def resume(self,sid, *, fallback_cwd=None):
        self.require_connection()
        cwd,closed = self.session(sid)
        if closed:
            raise ValueError('ACP 会话已关闭')
        if sid not in self.active:
            if fallback_cwd is not None and not Path(cwd).is_dir():
                cwd = str(fallback_cwd)
            response = self.transport.call('session/resume',dict(sessionId=sid,cwd=cwd,mcpServers=[]))
            self.configure_session(sid, response)
            self.active.add(sid)
            # Resume may emit progress or model notices after the original reply.
            with closing(sqlite3.connect(self.db)) as db:
                last_boundary = db.execute(
                    "SELECT kind FROM updates WHERE session=? AND kind IN ('user','idle') ORDER BY seq DESC LIMIT 1",
                    (sid,),
                ).fetchone()
            if last_boundary == ('user',):
                self.journal(sid,'gap',dict(text='连接中断期间的进度未采集'))
                self.journal(sid,'idle',dict(outcome='unknown',error='执行终态未能确认，未重发任务'))

    def finish(self,sid,future):
        try:
            response = future.result()
            reason = response['stopReason']
            outcomes = {'end_turn': 'succeeded', 'cancelled': 'interrupted'}
            result = dict(outcome=outcomes.get(reason, 'failed'), stopReason=reason)
            if isinstance(response.get('usage'), dict):
                result['usage'] = response['usage']
        except ConnectionError as exc:
            result = dict(outcome='unknown', error=str(exc))
        except Exception as exc:
            result = dict(outcome='failed',error=str(exc))
        try:
            self.journal(sid,'idle',result)
        finally:
            with self.receipt_lock:
                if self.pending_prompts.get(sid) is future:
                    del self.pending_prompts[sid]

    def track_prompt(self, sid, future):
        with self.receipt_lock:
            self.pending_prompts[sid] = future
        future.add_done_callback(lambda reply: self.finish(sid, reply))

    def observe_turn(self, sid):
        with self.receipt_lock:
            if sid in self.pending_prompts:
                return 'pending', []
        messages = self.context(sid)
        for index in range(len(messages) - 1, -1, -1):
            if messages[index]['type'] == 'user':
                turn = messages[index:]
                # A late progress notification cannot revoke a confirmed prompt reply.
                receipt = turn_receipt(turn)
                if receipt and receipt.get('outcome') in ('succeeded', 'interrupted', 'failed'):
                    return receipt['outcome'], turn[:turn.index(receipt) + 1]
                return 'unknown', turn
        return 'unknown', []

    def recover_session(self, cwd, excluded):
        with closing(sqlite3.connect(self.db)) as db:
            rows = db.execute("SELECT s.id,u.body FROM sessions s JOIN updates u ON u.session=s.id WHERE s.cwd=? AND s.closed=0 AND u.kind='late_session'", (str(cwd),)).fetchall()
        rows = [(sid,raw) for sid,raw in rows if sid not in excluded]
        if len(rows) != 1:
            return None
        sid, raw = rows[0]
        self.resume(sid)
        self.configure_session(sid, json.loads(raw))
        return sid

    def prompt_status(self, sid, prompt):
        context = self.session_context(sid)
        users = [i for i,m in enumerate(context) if m.get('type') == 'user' and m.get('text') == prompt]
        if not users:
            return 'unseen'
        start = users[-1] + 1
        end = next((i for i in range(start, len(context)) if context[i]['type'] == 'user'), len(context))
        receipt = turn_receipt(context[start:end])
        return receipt.get('outcome', 'unknown') if receipt else 'running'

    def send_prompt(self, sid, text) -> None:
        try:
            self.resume(sid)
        except (RuntimeError, OSError, ValueError) as exc:
            raise PromptNotSent(f'消息未发送：{exc}') from exc
        self.journal(sid,'user',dict(text=text))
        try:
            future = self.transport.submit('session/prompt',dict(sessionId=sid,prompt=[dict(type='text',text=text)]))
        except ConnectionError as exc:
            # submit rejects a closed transport before allocating a request ID.
            self.journal(sid, 'idle', {'outcome':'failed','error':'消息未发送：连接已关闭'})
            raise PromptNotSent('消息未发送：执行引擎连接已关闭') from exc
        except RequestUnconfirmed as exc:
            self.journal(sid, 'idle', {'outcome':'unknown','error':'Prompt submission unconfirmed'})
            self.track_prompt(sid, exc.future)
            raise PromptUnconfirmed(str(exc)) from exc
        self.track_prompt(sid, future)

    def session_context(self, sid):
        self.resume(sid)
        return self.context(sid)

    def interrupt_session(self, sid) -> None:
        self.resume(sid)
        self.transport.write(dict(method='session/cancel',params={'sessionId':sid}))

    def catalog(self):
        if self.model_options is None:
            workspace = self.root / (self.engine_id + '-model-catalog')
            workspace.mkdir(exist_ok=True)
            sid = self.open_session(workspace)
            self.close_session(sid)
            self.forget(sid)
        opt = self.model_options or {}
        values = [{**self.model_identity(v['value']), 'name': v['name']} for v in choices(opt)]
        return opt.get('currentValue'),values

    def reasoning_options(self, model):
        value = self.model_value(model) if model else self.catalog()[0]
        if value not in self.efforts_by_model:
            workspace = self.root / (self.engine_id + '-model-catalog')
            workspace.mkdir(exist_ok=True)
            sid = self.open_session(workspace)
            try:
                response = self.transport.call('session/set_config_option',
                    dict(sessionId=sid, configId='model', value=value))
                self.efforts_by_model[value] = choices(effort_option(response))
            finally:
                self.close_session(sid)
                self.forget(sid)
        return self.efforts_by_model[value]

    def close_session(self,sid, *, fallback_cwd=None):
        if not self.session(sid)[1]:
            self.resume(sid, fallback_cwd=fallback_cwd)
            try:
                self.transport.call('session/close',dict(sessionId=sid))
            except RequestUnconfirmed as exc:
                def record_close(future):
                    if not future.cancelled() and future.exception() is None:
                        self.mark_closed(sid)
                exc.future.add_done_callback(record_close)
                raise
            self.mark_closed(sid)

    def mark_closed(self, sid):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('UPDATE sessions SET closed=1 WHERE id=?', (sid,))
        self.active.discard(sid)

    def claim_session(self, sid, on_created):
        try:
            claimed = on_created(sid)
        except Exception:
            self.release_unowned(sid)
            raise
        if not claimed:
            self.release_unowned(sid)
        return claimed

    def release_unowned(self, sid):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('INSERT OR IGNORE INTO pending_releases VALUES(?,?)', (self.url, sid))
        self.retry_releases()

    def retry_releases(self):
        with self.release_lock:
            with closing(sqlite3.connect(self.db)) as db:
                pending = db.execute('SELECT session FROM pending_releases WHERE endpoint=?', (self.url,)).fetchall()
            for (sid,) in pending:
                try:
                    if not self.session(sid)[1]:
                        self.connect()
                    # The owner may already have deleted the original task directory.
                    self.close_session(sid, fallback_cwd=self.root)
                except (RuntimeError, OSError, ValueError):
                    continue
                self.forget(sid)

    def forget(self,sid):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DELETE FROM updates WHERE session=?',(sid,))
            db.execute('DELETE FROM sessions WHERE id=? AND closed=1',(sid,))
            db.execute('DELETE FROM tool_policies WHERE session=?',(sid,))
            db.execute('DELETE FROM pending_releases WHERE endpoint=? AND session=?',(self.url,sid))

    def info(self):
        self.require_connection()
        return {'version': self.transport.info.get('agentInfo', {}).get('version') or 'ACP'}

    def models(self):
        self.require_connection()
        return self.catalog()[1]

    def current_model(self):
        self.require_connection()
        value = self.catalog()[0]
        if not value:
            raise ValueError('无法确定执行引擎当前使用的模型')
        return self.model_identity(value)

    def session_info(self,sid):
        if self.session(sid)[1]:
            return {'id':sid, 'closed':True}
        self.require_connection()
        with self.receipt_lock:
            return {'id':sid, 'pending': sid in self.pending_prompts}

    def model_identity(self, value):
        return {'providerID': self.engine_id, 'id': value}

    def model_value(self, model):
        return model['id']

    def set_model(self,sid,model):
        self.resume(sid)
        response = self.transport.call('session/set_config_option',dict(sessionId=sid,configId='model',value=self.model_value(model)))
        effort = model.get('reasoning_effort')
        if effort is not None:
            option = effort_option(response)
            if effort not in {v['value'] for v in choices(option)}:
                raise ValueError('当前会话的模型不支持所选推理强度')
            updated = self.transport.call('session/set_config_option', dict(sessionId=sid, configId=option['id'], value=effort))
            if effort_option(updated).get('currentValue') != effort:
                raise ValueError('执行引擎未确认所选推理强度')


class AcpEngine:
    def __init__(self, root):
        self.instance = self.client_type(root)

    def client(self):
        return self.instance

    def start(self):
        self.instance.connect()
        return self.instance

    def stop(self):
        self.instance.stop()
