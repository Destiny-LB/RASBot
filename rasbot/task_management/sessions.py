"""View bound task sessions and record follow-up conversations."""
import hashlib
import json
import threading
from rasbot.engines.contract import SessionClient, owns_session
from rasbot.engines.catalog import ENGINES


PANEL_SEND_STATES = ('task_succeeded', 'validation_failed', 'execution_failed', 'cancelled')
PANEL_LOCK = threading.RLock()
SNAPSHOT_LOCK = threading.Lock()


def save_session_snapshot(store, identity, messages):
    # Persist a content-addressed snapshot; do not copy private reasoning to the UI.
    visible = []
    for message in messages:
        message = dict(message)
        message.pop('native', None)
        if isinstance(message.get('content'), list):
            message['content'] = [{k:v for k,v in part.items() if k != 'native'}
                for part in message['content'] if part.get('type') != 'reasoning']
        visible.append(message)
    raw = json.dumps(visible, ensure_ascii=False, sort_keys=True)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    root = store.root / 'runs' / identity
    root.mkdir(parents=True, exist_ok=True)
    artifact = root / ('panel-' + digest[:16] + '.json')
    with SNAPSHOT_LOCK:
        if not artifact.exists():
            artifact.write_text(raw, encoding='utf-8')
            with store.connect() as c:
                store.event(c, identity, 'panel.snapshot', {'artifact': str(artifact), 'sha256': digest})
    return visible


class Service:
    def __init__(self, runtime, client: SessionClient | None=None):
        self.store = runtime.store
        self.client = client

    def panel_view(self, identity):
        task = self.store.get(identity)
        result = task['result']
        sid = result.get('session_id')
        if not sid:
            raise ValueError('任务尚无可用的执行会话')
        def archived_view(messages):
            owner = result['engine_id']
            return dict(task_id=identity, engine_id=owner, engine_label=ENGINES[owner].label, session={'id': sid},
                        messages=messages, can_send=False, can_interrupt=False, archived=True,
                        workspace=result.get('native_workspace') or result.get('workspace', ''), state=task['state'])

        archive = ENGINES[result['engine_id']].read_archive
        if not owns_session(self.client, result):
            return archived_view(archive(self.store.root, sid))
        try:
            session = self.client.session_info(sid)
            if session.get('closed') is not True:
                messages = self.client.context(sid)
        except (RuntimeError, OSError, ValueError):
            if task['state'] not in PANEL_SEND_STATES:
                raise
            history = archive(self.store.root, sid)
            if not history:
                raise
            return archived_view(history)
        if session.get('closed') is True:
            return archived_view(archive(self.store.root, sid))
        visible = save_session_snapshot(self.store, identity, messages)
        return {'task_id': identity, 'engine_id':self.client.engine_id, 'engine_label':ENGINES[self.client.engine_id].label, 'session': session, 'messages': visible,
                'can_send': task['state'] in PANEL_SEND_STATES and not session.get('pending', False), 'can_interrupt': task['state'] == 'engine_running',
                'workspace': result.get('native_workspace') or result.get('workspace', ''),
                'state': task['state']}

    def panel_send(self, identity, text):
        if not isinstance(text, str) or not text.strip() or len(text) > 20000:
            raise ValueError('消息需要包含 1–20000 个字符')
        with PANEL_LOCK:
            task = self.store.get(identity)
            sid = self.bound(task)
            if task['state'] not in PANEL_SEND_STATES:
                raise ValueError('请等待当前任务结束后再发送消息。')
            session = self.client.session_info(sid)
            if session.get('pending'):
                raise ValueError('请等待上一条消息执行结束后再发送。')
            if session.get('closed') is True:
                raise ValueError('会话已关闭，仅可查看历史记录')
            with self.store.connect() as c:
                self.store.event(c, identity, 'panel.user_message', {'text': text, 'kind': 'manual_intervention'})
            self.client.send_prompt(sid, text)
        return {'accepted': True}

    def bound(self, task):
        result = task['result']
        if not result.get('session_id') or not owns_session(self.client, result):
            raise ValueError('Task has no session on the configured engine; do not resubmit blindly')
        return result['session_id']
