"""ACP stdio transport. Responses and server requests share a single reader."""
import json
import subprocess
import threading
from concurrent.futures import Future, TimeoutError


class RequestUnconfirmed(RuntimeError):
    def __init__(self, method, future):
        super().__init__('ACP 请求未确认：' + method)
        self.future = future


class Transport:
    # Internal control waits; prompts use submit() without an execution deadline.
    control_timeout = 5
    session_timeout = 15

    def __init__(self, command, update, *, env=None):
        self.update = update
        self.lock = threading.RLock()
        self.pending = {}
        self.counter = 0
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        self.reader = threading.Thread(target=self.read, daemon=True)
        self.reader.start()
        try:
            self.info = self.call('initialize', {'protocolVersion': 1, 'clientCapabilities': {}})
            if self.info.get('protocolVersion') != 1:
                raise RuntimeError('执行引擎未协商到 ACP v1')
        except Exception:
            self.close()
            raise

    def write(self, message):
        with self.lock:
            try:
                self.process.stdin.write((json.dumps(dict(jsonrpc='2.0', **message))+'\n').encode())
                self.process.stdin.flush()
            except (ValueError, OSError) as exc:
                raise RuntimeError('ACP 连接已中断') from exc

    def submit(self, method, params):
        with self.lock:
            if self.pending is None:
                raise ConnectionError("ACP transport is closed")
            self.counter += 1
            key = self.counter
            future = self.pending[key] = Future()
            try:
                self.write(dict(id=key, method=method, params=params))
            except RuntimeError as exc:
                if method in ('session/prompt', 'session/close', 'session/new'):
                    raise RequestUnconfirmed(method, future) from exc
                self.pending.pop(key, None)
                raise
            return future

    def call(self, method, params):
        future = self.submit(method, params)
        try:
            timeout = self.session_timeout if method in ('initialize', 'session/new', 'session/load', 'session/resume') else self.control_timeout
            return future.result(timeout=timeout)
        except TimeoutError as exc:
            raise RequestUnconfirmed(method, future) from exc

    def read(self):
        try:
            for line in self.process.stdout:
                msg = json.loads(line)
                if 'method' in msg:
                    self.update(self, msg)
                    continue
                with self.lock:
                    future = self.pending.pop(msg.get('id'), None)
                if future is not None:
                    if 'error' in msg:
                        future.set_exception(RuntimeError('ACP: '+str(msg['error'].get('message','ACP error'))))
                    else:
                        future.set_result(msg.get('result', {}))
        finally:
            with self.lock:
                pending, self.pending = self.pending, None
            for future in pending.values():
                future.set_exception(ConnectionError('ACP 会话连接中断'))
            self.process.stdout.close()

    def close(self):
        with self.lock:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.reader.join(timeout=5)
