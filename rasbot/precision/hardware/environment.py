"""SSH environment for NPU, GPU and an optional jump host."""
import re
import ipaddress
import json
import os
import secrets
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import AuthenticationError
from multiprocessing.connection import Client, Listener
from pathlib import Path
from . import CONNECT_ENVIRONMENT_HINT, SSH_COMMAND
from rasbot.engines.contract import PromptNotSent, PromptUnconfirmed, owns_session

from rasbot.settings import protect

ROLES = ("jump", "npu", "gpu")
SMOKE = "ops-math-v910-aclnnExpm1"
ENGINE_SWITCH_BLOCKERS = {
    "configuring": "精度测试环境正在配置",
    "cancelling": "精度测试环境正在取消配置",
    "smoke": "精度测试环境正在运行冒烟测试",
}


def valid_node_roles(nodes):
    return isinstance(nodes, dict) and {"npu", "gpu"} <= nodes.keys() <= set(ROLES)


def configuration_result(text):
    """Read the final JSON object after any ACP progress messages."""
    text = text.strip().removesuffix("```").rstrip()
    if text.endswith("}"):
        start = text.rfind("{")
        while start >= 0:
            try:
                return json.loads(text[start:])
            except json.JSONDecodeError:
                start = text.rfind("{", 0, start)
    raise ValueError("配置回复末尾缺少完整的队列 JSON 对象（queue_role、root、server）")


def node_topology(nodes):
    return {role: {key: node[key] for key in ("host", "port", "user")}
            for role, node in nodes.items()}


def write_json(path, value):
    temp = path.with_suffix("." + uuid.uuid4().hex + ".tmp")
    try:
        temp.write_text(json.dumps(value, ensure_ascii=False), encoding="utf8")
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def remote_call(bridge, role, command, data=b"", timeout=60):
    spec = json.loads(Path(bridge).read_text(encoding="utf8"))
    key = bytes.fromhex(protect(spec["key"], decrypt=True))
    with Client(tuple(spec["address"]), authkey=key) as conn:
        conn.send_bytes(json.dumps([role, command, timeout]).encode())
        conn.send_bytes(data or b"")
        if not conn.poll(timeout + 5):
            raise TimeoutError("SSH 命令等待超时")
        status = conn.recv_bytes().decode()
        output = conn.recv_bytes()
        if status == "timeout":
            raise TimeoutError(output.decode(errors="replace"))
        if status != "ok":
            raise RuntimeError(output[-1200:].decode(errors="replace"))
        return output


class Environment:
    def __init__(self, runtime, engine):
        self.runtime, self.engine = runtime, engine
        self.root = runtime.store.root
        self.profile = self.root / "ssh-nodes.json"
        self.bridge = self.root / "ssh-session.json"
        self.bridge.unlink(missing_ok=True)
        self.connection_id = None
        self.clients = {}
        self.nodes = {}
        self.listener = None
        self.lock = threading.RLock()
        self.run = {}
        runtime.store.hardware_environment = self
        self.setup_state = self.root / "environment-setup.json"
        if self.setup_state.exists():
            self.run = json.loads(self.setup_state.read_bytes())

    def engine_switch_blocker(self):
        with self.lock:
            return ENGINE_SWITCH_BLOCKERS.get(self.run.get("state"), "")

    def remember_route(self, config):
        route = dict(queue_role=config["queue_role"], queue_root=config["root"],
                     execution_target=config["server"], nodes=config["nodes"])
        if not self.run.get("configuration_passed") or any(self.run.get(k) != v for k, v in route.items()):
            self.update(state="configured", configuration_passed=True, reason="", **route)

    def discover_route(self):
        from .atk_queue import check_route
        if not valid_node_roles(self.clients):
            raise ValueError(CONNECT_ENVIRONMENT_HINT)
        nodes = node_topology(self.nodes)
        script = Path(__file__).with_name("queue_probe.py").read_bytes()
        routes, proven, errors = [], [], []
        for role in self.clients:
            try:
                roots = json.loads(remote_call(str(self.bridge), role, "python3 - discover", script, timeout=8))
            except (RuntimeError, OSError, EOFError, ValueError) as exc:
                raise ValueError(f"{role} 队列探测失败：{exc}") from exc
            for root in roots:
                config = dict(queue_role=role, root=root, nodes=nodes, bridge=str(self.bridge))
                try:
                    result = check_route(config)
                    config["server"] = result["server"]
                except ValueError as exc:
                    errors.append(f"{role} {root}: {exc}")
                    continue
                routes.append(config)
                if result["proven"]:
                    proven.append(config)
        routes = proven or routes
        if len(routes) != 1:
            reason = "发现多条可用队列路径" if routes else "未发现可用队列路径"
            raise ValueError(reason + "，请在平台设置中运行环境配置。" + " ".join(errors))
        write_json(self.root / "hardware.json", routes[0])
        self.remember_route(routes[0])
        return routes[0]

    def saved(self):
        return json.loads(self.profile.read_bytes()) if self.profile.exists() else {}

    def public(self):
        with self.lock:
            saved = self.saved()
            nodes = saved or self.nodes
            connected = {role: bool(c.get_transport() and c.get_transport().is_active())
                         for role, c in self.clients.items()}
            return {"nodes": {r: dict(host=n["host"], port=n["port"], user=n["user"],
                                      password_saved=bool(saved.get(r, {}).get("secret"))) for r, n in nodes.items()},
                    "connected": connected, "all_connected": valid_node_roles(connected) and all(connected.values()),
                    "run": dict(self.run)}

    def parse(self, rows):
        if not valid_node_roles(rows):
            raise ValueError("请填写 NPU 和 GPU 的连接信息，跳板机可选")
        saved = self.saved()
        result = {}
        for role, row in rows.items():
            ip = str(ipaddress.ip_address(row["host"].strip()))
            port = int(row["port"])
            user = row["user"].strip()
            if not user or not 0 < port < 65536:
                raise ValueError("请检查用户名和端口")
            node = dict(host=ip, port=port, user=user)
            password = row.get("password")
            prior = saved.get(role, {})
            if password:
                node["secret"] = protect(password)
            elif all(prior.get(k) == v for k, v in node.items()) and prior.get("secret"):
                node["secret"] = prior["secret"]
            else:
                raise ValueError(role + " 需要密码")
            result[role] = node
        return result

    def save(self, rows):
        with self.lock:
            write_json(self.profile, self.parse(rows))
            return self.public()

    def connect(self, rows):
        try:
            import paramiko
        except ImportError:
            raise ValueError("运行平台的 Python 环境缺少 SSH 依赖，请在项目目录运行 python -m pip install -e .") from None
        with self.lock:
            nodes = self.parse(rows)
            clients = {}
            pins = self.root / "ssh-known-hosts"
            try:
                for role, node in nodes.items():
                    c = clients[role] = paramiko.SSHClient()
                    c.load_system_host_keys()
                    if not pins.exists():
                        pins.touch()
                    c.load_host_keys(str(pins))
                    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                    try:
                        c.connect(node["host"], port=node["port"], username=node["user"],
                                  password=protect(node["secret"], decrypt=True), timeout=12,
                                  auth_timeout=12, banner_timeout=12, look_for_keys=False, allow_agent=False)
                    except Exception as exc:
                        raise RuntimeError(role + " 连接失败：" + type(exc).__name__) from None
                    c.get_transport().set_keepalive(30)
                topology = node_topology(nodes)
                topology_changed = self.run.get("nodes") and self.run["nodes"] != topology
                if topology_changed and self.engine_switch_blocker():
                    raise ValueError("请先完成当前配置与验证")
                config = self.root / "hardware.json"
                previous = json.loads(config.read_bytes()) if config.exists() else {}
                invalidate = bool(previous and (previous.get("nodes") != topology or not previous.get("queue_role")))
                if invalidate:
                    self.check_queue_change()
                self.disconnect()
                self.clients, self.nodes = clients, nodes
                key = secrets.token_bytes(32)
                listener = Listener(("127.0.0.1", 0), authkey=key, backlog=8)
                self.listener = listener
                threading.Thread(target=self.listen, args=(listener, clients), daemon=True).start()
                write_json(self.bridge, dict(address=listener.address, key=protect(key.hex())))
                self.connection_id = uuid.uuid4().hex
                if topology_changed or invalidate:
                    self.update(state="idle", configuration_passed=False, task=None, reason="", nodes={})
                if invalidate:
                    config.unlink(missing_ok=True)
            except Exception:
                for c in clients.values():
                    c.close()
                raise
            return self.public()

    def listen(self, listener, clients):
        while self.listener is listener:
            try:
                conn = listener.accept()
            except (OSError, EOFError, AuthenticationError):
                continue
            except ValueError:
                break
            threading.Thread(target=self.handle, args=(conn, clients), daemon=True).start()

    @staticmethod
    def handle(conn, clients):
        with conn:
            try:
                role, command, timeout = json.loads(conn.recv_bytes(65536))
                data = conn.recv_bytes()
                transport = clients[role].get_transport()
                with transport.open_session(timeout=15) as channel:
                    channel.settimeout(timeout)
                    channel.exec_command(command)
                    def send():
                        if data:
                            channel.sendall(data)
                        channel.shutdown_write()
                    with ThreadPoolExecutor(1) as pool:
                        sender = pool.submit(send)
                        output, errors = bytearray(), bytearray()
                        deadline = time.monotonic() + timeout
                        while True:
                            if channel.recv_ready():
                                output.extend(channel.recv(65536))
                            if channel.recv_stderr_ready():
                                errors.extend(channel.recv_stderr(65536))
                            # Some queue hosts send the exit status before their final output packets.
                            if ((channel.eof_received or channel.closed) and channel.exit_status_ready()
                                    and not channel.recv_ready() and not channel.recv_stderr_ready()):
                                break
                            if time.monotonic() >= deadline:
                                channel.close()
                                raise TimeoutError("SSH 命令超时")
                            time.sleep(.005)
                        sender.result()
                    if channel.recv_exit_status():
                        raise RuntimeError(errors[-1200:].decode(errors="replace"))
                conn.send_bytes(b"ok")
                conn.send_bytes(output)
            except Exception as exc:
                conn.send_bytes(b"timeout" if isinstance(exc, TimeoutError) else b"error")
                conn.send_bytes(str(exc).encode())

    def disconnect(self, *, user_requested=False):
        with self.lock:
            if user_requested and self.engine_switch_blocker():
                raise ValueError("配置或冒烟进行中，请等待流程结束后再断开")
            listener, self.listener = self.listener, None
            if listener:
                listener.close()
            self.bridge.unlink(missing_ok=True)
            for c in self.clients.values():
                c.close()
            self.clients = {}
            self.nodes = {}
            return self.public()

    def update(self, **fields):
        self.run.update(fields)
        write_json(self.setup_state, self.run)

    def cancel_configuration(self):
        with self.lock:
            if self.run.get("state") not in ("configuring", "cancelling"):
                raise ValueError("没有进行中的环境配置")
            client = self.engine.client
            if not owns_session(client, self.run):
                raise ValueError("请连接创建配置会话的执行引擎")
            if self.run["state"] != "cancelling":
                self.update(state="cancelling", reason="正在确认配置会话停止")
            self.tick()
            return self.public()

    def cleanup_previous(self):
        client = self.engine.client
        for entry in list(self.run.get("cleanup", [])):
            if not owns_session(client, entry):
                continue
            if owns_session(client, self.run) and entry["session"] == self.run.get("session"):
                continue
            try:
                client.close_session(entry["session"])
            except (RuntimeError, OSError):
                continue
            self.update(cleanup=[item for item in self.run["cleanup"] if item != entry])

    def check_queue_change(self):
        from rasbot.evolution.states import active_runs
        store = self.runtime.store
        with store.connect() as db:
            busy = db.execute("SELECT 1 FROM task_workflows w JOIN tasks t ON t.id=w.task_id WHERE w.active=1 AND t.domain='precision' LIMIT 1").fetchone()
            evolving = active_runs(db, 'precision').fetchone()
        if busy or evolving:
            raise ValueError("精度任务或演进正在使用当前环境，结束后可切换环境")

    def configure(self):
        with self.lock:
            if not self.public()["all_connected"]:
                raise ValueError(CONNECT_ENVIRONMENT_HINT)
            if self.engine_switch_blocker():
                raise ValueError("验证正在进行")
            client = self.engine.client
            repo = self.runtime.repo
            sid = client.open_session(str(repo))
            cleanup = list(self.run.get("cleanup", []))
            if self.run.get("session") and (self.run["session"] != sid or not owns_session(client, self.run)):
                cleanup.append({key: self.run.get(key) for key in ("session", "engine_id", "engine_url")})
            self.run = {}
            self.update(state="configuring", cleanup=cleanup, session=sid, engine_url=client.url, engine_id=client.engine_id, request=uuid.uuid4().hex, nodes=node_topology(self.nodes))
            self.cleanup_previous()
            from rasbot.engines.models import apply_model
            try:
                apply_model(self.runtime.store, client, sid)
            except (ValueError, RuntimeError, OSError) as error:
                self.update(state="failed", reason=str(error))
                return self.public()
            roles = "、".join(self.nodes)
            prompt = ("按照 docs/NEW_USER_SETUP.md、ATK 手册配置 NPU、GPU 双标杆和 atk_queue。"
                      f"保持已有可用环境。可用的 SSH 角色为 {roles}。"
                      "用下列命令执行远端 shell；使用 --stdin 可通过标准输入传输文件。无需读取凭据。"
                      f'\n& "{sys.executable}" "{SSH_COMMAND}" "{self.bridge}" ROLE "COMMAND"'
                      "先检查已连接设备的现有部署，优先复用已验证的队列、worker 和 NPU 执行目标。"
                      "如发现多套部署，以已有完整精度任务的成功回执和当前可达性选择队列。"
                      "核对队列主机上的 worker 使用的目录，并从该主机确认执行目标指向连接的 NPU。"
                      "保留其他队列及作业。完成后只返回 JSON 对象，queue_role 为实际队列主机的角色"
                      f"（从 {roles} 中选择），root 为该主机上包含 .atk_queue 的仓库绝对路径，"
                      "server 为从队列主机提交给 ATK 的实际 NPU 执行目标。")
            self.send_configuration_prompt(prompt)
            return self.public()

    def send_configuration_prompt(self, prompt):
        try:
            self.engine.client.send_prompt(self.run["session"], prompt)
        except PromptUnconfirmed:
            self.update(reason="正在等待执行引擎确认配置请求")
        except PromptNotSent as exc:
            self.update(state="failed", reason=str(exc))

    def start_smoke(self):
        with self.lock:
            status = self.public()
            if not status["all_connected"]:
                raise ValueError(CONNECT_ENVIRONMENT_HINT)
            if self.engine_switch_blocker():
                raise ValueError("验证正在进行")
            request = self.run.get("smoke_request") or uuid.uuid4().hex
            self.update(smoke_request=request)
            tid = self.runtime.create("precision", SMOKE, request_id=request)
            self.update(state="smoke", task=tid, reason="", smoke_request=None)
            return self.public()

    def stop_configuration_session(self, client, sid, outcome):
        try:
            if outcome == "unknown":
                client.close_session(sid)
                self.update(state="cancelled", reason="已确认配置会话关闭，请核对硬件配置")
            elif not self.run.get("interrupt_sent"):
                client.interrupt_session(sid)
                self.update(interrupt_sent=True, reason="已请求中断，正在等待执行引擎确认")
        except (RuntimeError, OSError, ValueError) as exc:
            reason = f"尚未确认配置会话停止，将重试：{exc}"
            if self.run.get("reason") != reason:
                self.update(reason=reason)

    def tick(self):
        with self.lock:
            if self.run.get("cleanup"):
                self.cleanup_previous()
            state = self.run.get("state")
            if state not in ("configuring", "cancelling", "smoke"):
                return
            if state != "smoke":
                c = self.engine.client
                if not owns_session(c, self.run):
                    return
                sid = self.run["session"]
                outcome, ctx = c.observe_turn(sid)
                cancelling = state == "cancelling"
                marker = self.run.get("repair_prompt")
                if outcome != "pending" and marker and (not ctx or marker not in ctx[0].get("text", "")):
                    outcome = "unknown"
                if cancelling and outcome in ("pending", "unknown"):
                    return self.stop_configuration_session(c, sid, outcome)
                if outcome == "pending":
                    return
                if outcome == "unknown":
                    return self.update(state="inconclusive", reason="无法取得本次配置的最终回执，请核对硬件配置")
                if outcome == "interrupted":
                    return self.update(state="cancelled", reason="执行引擎已确认配置中断")
                if outcome != "succeeded":
                    return self.update(state="failed", reason="环境配置会话失败")
                if not self.clients:
                    if cancelling:
                        return self.update(state="inconclusive", reason="取消前配置会话已完成，硬件未连接，结果未经核验")
                    reason = "配置会话已完成，请连接精度测试环境以核验结果"
                    if self.run.get("reason") != reason:
                        self.update(reason=reason)
                    return
                problem = ""
                try:
                    message = next((m for m in reversed(ctx) if m.get("type") == "assistant"), {})
                    text = "".join(p.get("text", "") for p in message.get("content", []) if p.get("type") == "text").strip()
                    route = configuration_result(text)
                    role, root, server = (route.get(k) for k in ("queue_role", "root", "server"))
                    if not isinstance(role, str) or role not in self.nodes or not isinstance(root, str) or not root.startswith("/") or not isinstance(server, str) or not re.fullmatch(r"[\w@.:-]+", server) or server.startswith("-"):
                        raise ValueError("请返回有效的 queue_role、root 和 server")
                    target = dict(queue_role=role, root=root, server=server,
                                  nodes=self.run["nodes"], bridge=str(self.bridge))
                    from .atk_queue import check_route
                    check_route(target)
                    config = self.root / "hardware.json"
                    if not config.exists() or json.loads(config.read_bytes()) != target:
                        if config.exists():
                            self.check_queue_change()
                        write_json(config, target)
                except (OSError, ValueError, RuntimeError) as exc:
                    problem = f"环境配置核验失败：{exc}"
                if problem:
                    if cancelling or self.run.get("repair_prompt"):
                        return self.update(state="failed", reason=problem)
                    marker = "队列修复请求 " + self.run["request"]
                    self.update(repair_prompt=marker, reason=problem + "，正在原会话修复一次")
                    self.send_configuration_prompt(marker + "。平台核验结果：" + problem + "。请修复目标队列并复核，保留已有作业。")
                    return
                self.update(state="configured", reason="", configuration_passed=True,
                            queue_role=role, queue_root=root, execution_target=server)
            elif self.clients:
                task = self.runtime.store.get(self.run["task"])
                result = task["result"]
                if task["state"] in ("execution_failed","validation_failed","cancelled"):
                    self.update(state="failed", reason=result.get("error") or "冒烟任务失败")
                elif task["state"] == "task_succeeded":
                    if result.get("delivery_status") == "verified":
                        self.update(state="ready", reason="")
                    else:
                        self.update(state="failed", reason=result.get("delivery_reason") or "冒烟任务缺少可核验的真机比较证据")
