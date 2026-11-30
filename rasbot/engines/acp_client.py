"""Shared ACP sessions, progress journal, model selection and lifecycle."""
from contextlib import closing
import json
import sqlite3
import threading
import time


class AcpClient:
    transport_name = 'acp'
    requested_mode = None

    def start_transport(self):
        raise NotImplementedError

    def __init__(self, root, instance):
        self.root = root
        self.url = self.engine_id + ':' + instance.resolve().as_posix()
        self.db = root / (self.engine_id + '-sessions.db')
        self.transport = None
        self.active = set()
        self.model_options = None
        self.start_lock = threading.Lock()
        with closing(sqlite3.connect(self.db)) as db, db:
            db.executescript("""CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY, cwd TEXT, closed INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS updates(seq INTEGER PRIMARY KEY, session TEXT, kind TEXT, body TEXT, received_ms INTEGER NOT NULL);
                CREATE INDEX IF NOT EXISTS session_updates ON updates(session,seq);""")

    def connect(self):
        with self.start_lock:
            if self.transport and self.transport.reader.is_alive() and self.transport.process.poll() is None:
                return
            self.transport = self.start_transport()
            self.active.clear()
            self.model_options = None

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
                option_id = choices.get('allow_once') or choices.get('allow_always')
                if option_id:
                    outcome = {'outcome': 'selected', 'optionId': option_id}
            transport.write({'id': msg['id'], 'result': {'outcome': outcome}})
            if owned:
                self.journal(sid, 'permission', {
                    'toolCallId': par.get('toolCall', {}).get('toolCallId'),
                    'requestId': msg['id'], **outcome,
                })
        elif 'id' in msg:
            transport.write(dict(id=msg['id'],error=dict(code=-32601,message='Unsupported client method')))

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

    def new(self, cwd):
        self.require_connection()
        r = self.transport.call('session/new',dict(cwd=str(cwd),mcpServers=[]))
        sid = r['sessionId']
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('INSERT INTO sessions(id,cwd) VALUES(?,?)',(sid,str(cwd)))
        self.active.add(sid)
        try:
            self.configure_session(sid, r)
        except Exception:
            self.close_session(sid)
            raise
        self.model_options = next((v for v in r.get('configOptions',[]) if v.get('category')=='model' or v.get('id')=='model'),None)
        return sid

    def context(self, sid):
        messages = []
        parts = None
        tools = {}
        mode = {}
        with closing(sqlite3.connect(self.db)) as db, db:
            for seq,kind,raw,stamp in db.execute('SELECT seq,kind,body,received_ms FROM updates WHERE session=? ORDER BY seq',(sid,)):
                u = json.loads(raw)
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
                    if kind == 'permission':
                        tool['state'].setdefault('permissions', []).append(u)
                        continue
                    if 'title' in u:
                        tool['name'] = u['title']
                    for field in ('status','content','rawOutput'):
                        if field in u:
                            tool['state'][field] = u[field]
        return messages

    def session(self,sid):
        with closing(sqlite3.connect(self.db)) as db, db:
            row = db.execute('SELECT cwd,closed FROM sessions WHERE id=?',(sid,)).fetchone()
        if not row:
            raise ValueError('ACP 会话不属于当前平台')
        return row

    def resume(self,sid):
        self.require_connection()
        cwd,closed = self.session(sid)
        if closed:
            raise ValueError('ACP 会话已关闭')
        if sid not in self.active:
            response = self.transport.call('session/resume',dict(sessionId=sid,cwd=cwd,mcpServers=[]))
            self.configure_session(sid, response)
            self.active.add(sid)
            ctx = self.context(sid)
            if ctx and ctx[-1]['type'] != 'idle':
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
        self.journal(sid,'idle',result)

    def open_session(self, cwd, title):
        return self.new(cwd)

    def send_prompt(self, sid, text):
        self.resume(sid)
        self.journal(sid,'user',dict(text=text))
        future = self.transport.submit('session/prompt',dict(sessionId=sid,prompt=[dict(type='text',text=text)]))
        future.add_done_callback(lambda result:self.finish(sid,result))
        return {'data':{'id':sid}}

    def session_context(self, sid):
        self.resume(sid)
        return self.context(sid)

    def interrupt_session(self, sid):
        self.resume(sid)
        self.transport.write(dict(method='session/cancel',params={'sessionId':sid}))
        return {}

    def catalog(self):
        if self.model_options is None:
            workspace = self.root / (self.engine_id + '-model-catalog')
            workspace.mkdir(exist_ok=True)
            sid = self.new(workspace)
            self.close_session(sid)
            self.forget(sid)
        opt = self.model_options or {}
        values = []
        for group in opt.get('options',[]):
            for v in group.get('options',[group]):
                values.append({**self.model_identity(v['value']), 'name':v.get('name', v['value'])})
        return opt.get('currentValue'),values

    def close_session(self,sid):
        if not self.session(sid)[1]:
            self.resume(sid)
            self.transport.call('session/close',dict(sessionId=sid))
            with closing(sqlite3.connect(self.db)) as db, db:
                db.execute('UPDATE sessions SET closed=1 WHERE id=?',(sid,))
            self.active.discard(sid)

    def forget(self,sid):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute('DELETE FROM updates WHERE session=?',(sid,))
            db.execute('DELETE FROM sessions WHERE id=? AND closed=1',(sid,))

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
        self.resume(sid)
        return {'id':sid}

    def model_identity(self, value):
        return {'providerID': self.engine_id, 'id': value}

    def model_value(self, model):
        return model['id']

    def set_model(self,sid,model):
        self.resume(sid)
        self.transport.call('session/set_config_option',dict(sessionId=sid,configId='model',value=self.model_value(model)))

    def permissions_for(self, sid):
        # ACP requests are answered synchronously in notification().
        return []

    def reply_permission(self, sid, key, reply):
        raise ValueError('权限请求已结束')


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
