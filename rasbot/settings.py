"""Local engine configuration; Windows secrets are protected with user DPAPI."""
import logging
import base64
import ctypes
import os
import sqlite3
from .engines.catalog import DEFAULT_ENGINE, ENGINES, installed
import threading


logger = logging.getLogger(__name__)


def protect(value, decrypt=False):
    if not value:
        return ''
    if os.name != 'nt':
        raise ValueError('本机引擎凭据管理目前仅支持 Windows。')
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_char))]
    raw = base64.b64decode(value) if decrypt else value.encode('utf-8')
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    output = Blob()
    fn = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise RuntimeError('本机凭据加密/解密失败，请重新配置。')
    try:
        result = ctypes.string_at(output.data, output.size)
        return result.decode('utf-8') if decrypt else base64.b64encode(result).decode('ascii')
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(output.data, ctypes.c_void_p))


class Settings:
    def __init__(self, store, *, environment_blockers=()):
        self.store = store
        self.environment_blockers = tuple(environment_blockers)
        self.lock = threading.RLock()
        self.backends = {}
        self.choice_path = store.root / 'selected-engine'
        self.catalogs = {}
        self.selected = ''
        self.store.selected_engine = ''

    def blocker(self):
        from .task_management.states import TASK_STATES
        from .evolution.states import active_runs
        with self.store.connect() as c:
            for row in c.execute('SELECT id,state FROM tasks'):
                if TASK_STATES.get(row['state']) not in ('succeeded','failed','cancelled'):
                    return '任务 '+row['id']+' 尚未结束'
            if c.execute("SELECT 1 FROM sqlite_master WHERE name='evolution_runs'").fetchone():
                run = active_runs(c).fetchone()
                if run:
                    return '演进任务 '+run['id']+' 尚未结束'
        for check in self.environment_blockers:
            reason = check()
            if reason:
                return reason
        return ''

    def bind(self, engine, key, client):
        temp = self.choice_path.with_suffix('.tmp')
        temp.write_text(key)
        temp.replace(self.choice_path)
        engine.client = self.guard(client)
        self.selected = self.store.selected_engine = key

    def probe(self, key):
        client = self.backend(key).start()
        info = client.info()
        if not isinstance(info, dict) or not info.get('version'):
            raise ValueError('执行引擎未响应')
        models = client.models()
        if not isinstance(models, list) or not models:
            raise ValueError('执行引擎没有可用模型')
        self.catalogs[key] = models
        return client

    def discover(self):
        clients = {}
        self.catalogs.clear()
        for key in installed():
            try:
                clients[key] = self.probe(key)
            except Exception as error:
                logger.info('执行引擎 %s 不可用: %s', key, error)
        return clients

    def select(self, engine, selected):
        with self.lock:
            self.ensure_idle()
            if selected not in self.catalogs:
                raise ValueError('所选执行引擎不可用')
            try:
                client = self.probe(selected)
            except Exception as error:
                self.catalogs.pop(selected, None)
                raise ValueError('所选执行引擎不可用') from error
            self.bind(engine, selected, client)
            return {'engine_id': selected, 'connected': True}

    def start(self, engine):
        with self.lock:
            clients = self.discover()
            saved = self.choice_path.read_text().strip() if self.choice_path.exists() else ''
            if saved in clients:
                self.bind(engine, saved, clients[saved])
            elif saved in ENGINES and self.blocker():
                # Unfinished work must stay bound to its original engine.
                self.selected = self.store.selected_engine = saved
                raise ValueError('当前任务的执行引擎不可用')
            elif clients:
                key = DEFAULT_ENGINE if DEFAULT_ENGINE in clients else next(iter(clients))
                self.bind(engine, key, clients[key])
            else:
                raise ValueError('无可用执行引擎')

    def guard(self, client):
        settings = self
        class Connection:
            def __getattr__(self, name):
                value = getattr(client, name)
                if not callable(value):
                    return value
                def call(*args, **kwargs):
                    with settings.lock:
                        return value(*args, **kwargs)
                return call

        return Connection()

    def ensure_idle(self):
        blocker = self.blocker()
        if blocker:
            raise ValueError(blocker+'，请先结束后再切换执行引擎。')

    def backend(self, key):
        if key not in ENGINES:
            raise ValueError('无可用执行引擎')
        if key not in self.backends:
            self.backends[key] = ENGINES[key].factory(self.store.root)
        return self.backends[key]

    def client_for_session(self, endpoint, owner):
        backend = self.backend(owner)
        if backend.client().url != endpoint:
            raise ValueError('找不到创建会话的执行引擎实例')
        return backend.start()

    def client(self):
        return self.backend(self.selected).client()

    def retry_session_releases(self):
        with self.lock:
            backends = list(self.backends.values())
        for backend in backends:
            try:
                backend.client().retry_releases()
            except (RuntimeError, OSError, ValueError, sqlite3.Error) as exc:
                logger.warning('执行引擎会话清理将在下次重试：%s', exc)

    def stop(self):
        for backend in self.backends.values():
            backend.stop()

    @property
    def label(self):
        return ENGINES[self.selected].label if self.selected else ''

    def public(self, *, refresh=False, include_models=False):
        from .engines.models import model_preferences
        with self.lock:
            if refresh:
                self.discover()
            prefs = model_preferences(self.store, self.selected)
            model = prefs.get('model')
            result = {
                'engine_id': self.selected,
                'engines': [{'id': key, 'label': spec.label, 'available': key in self.catalogs}
                            for key, spec in ENGINES.items()],
                'blocked': self.blocker(), 'model': model, 'reasoning_effort': prefs.get('reasoning_effort'),
            }
            if include_models:
                result['models'] = self.catalogs.get(self.selected, [])
                result['reasoning_options'] = []
                if result['models'] and (model is None or any(
                        all(m.get(k) == model.get(k) for k in ('id', 'providerID')) for m in result['models'])):
                    try:
                        result['reasoning_options'] = self.client().reasoning_options(model)
                    except (ValueError, RuntimeError, OSError) as error:
                        result['reasoning_error'] = str(error)
            return result
