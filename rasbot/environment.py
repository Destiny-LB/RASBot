"""Three-node SSH environment shared by configuration sessions and precision tasks."""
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

from .settings import protect

ROLES = ("jump", "npu", "gpu")
SMOKE = "ops-math-v910-aclnnExpm1"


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
        self.clients = {}
        self.nodes = {}
        self.listener = None
        self.lock = threading.RLock()
        self.run = {}
        runtime.store.hardware_environment = self
        self.setup_state = self.root / "environment-setup.json"
        if self.setup_state.exists():
            self.run = json.loads(self.setup_state.read_bytes())

    def remember_route(self, config):
        route = dict(queue_role=config["queue_role"], queue_root=config["root"],
                     execution_target=config["server"], nodes=config["nodes"])
        if not self.run.get("configuration_passed") or any(self.run.get(k) != v for k, v in route.items()):
            self.update(state="configured", configuration_passed=True, reason="", **route)

    def discover_route(self):
        from .hardware import check_route
        if set(self.clients) != set(ROLES):
            raise ValueError("请先连接硬件环境，再检查队列路径")
        nodes = node_topology(self.nodes)
        script = Path(__file__).with_name("queue_probe.py").read_bytes()
        routes, proven, errors = [], [], []
        for role in ROLES:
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
                    "connected": connected, "run": dict(self.run)}

    def parse(self, rows):
        if not isinstance(rows, dict) or set(rows) != set(ROLES):
            raise ValueError("请填写三台设备")
        saved = self.saved()
        result = {}
        for role in ROLES:
            row = rows[role]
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
                if topology_changed and self.run.get("state") in ("configuring","cancelling","smoke"):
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
                            if channel.exit_status_ready() and not channel.recv_ready() and not channel.recv_stderr_ready():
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
            if user_requested and self.run.get("state") in ("configuring", "cancelling", "smoke"):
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

    def session_context(self):
        with self.lock:
            client = self.engine.client
            if not self.run.get("session") or self.run["engine"] != client.url:
                raise ValueError("请连接创建配置会话的 OpenCode 服务")
            path = client.session_path(self.run["session"])
            return client.request("GET", path + "/context")["data"]

    def cancel_configuration(self):
        with self.lock:
            if self.run.get("state") not in ("configuring", "cancelling"):
                raise ValueError("没有进行中的环境配置")
            client = self.engine.client
            if self.run["engine"] != client.url:
                raise ValueError("请连接创建配置会话的 OpenCode 服务")
            self.update(state="cancelling", reason="正在确认配置会话停止")
            client.request("POST", client.session_path(self.run["session"]) + "/interrupt", {})
            return self.public()

    def cleanup_previous(self):
        client = self.engine.client
        for entry in list(self.run.get("cleanup", [])):
            if entry["engine"] != client.url or entry["session"] == self.run.get("session"):
                continue
            try:
                client.request("DELETE", client.session_path(entry["session"]))
            except (RuntimeError, OSError):
                continue
            self.update(cleanup=[item for item in self.run["cleanup"] if item != entry])

    def check_queue_change(self):
        store = self.runtime.store
        with store.connect() as db:
            busy = db.execute("SELECT 1 FROM precision_workflows WHERE active=1 LIMIT 1").fetchone()
            evolving = db.execute("""SELECT 1 FROM evolution_runs WHERE json_extract(body,'$.agent_id')='precision'
                AND json_extract(body,'$.state') NOT IN ('promoted','rejected','failed','cancelled','inconclusive') LIMIT 1""").fetchone()
        if busy or evolving:
            raise ValueError("精度任务或演进正在使用当前环境，结束后可切换环境")

    def configure(self):
        with self.lock:
            connected = self.public()["connected"]
            if not all(connected.get(r) for r in ROLES):
                raise ValueError("请先连接三台设备")
            if self.run.get("state") in ("configuring", "cancelling", "smoke"):
                raise ValueError("验证正在进行")
            client = self.engine.client
            repo = self.runtime.repo
            sid = client.request("POST", "/api/session", {"title":"RASBot 环境配置",
                                 "location":{"directory":str(repo)}})["data"]["id"]
            cleanup = list(self.run.get("cleanup", []))
            if self.run.get("session") and self.run["session"] != sid:
                cleanup.append({"session": self.run["session"], "engine": self.run["engine"]})
            self.run = {}
            self.update(state="configuring", cleanup=cleanup, session=sid, engine=client.url, request=uuid.uuid4().hex, nodes=node_topology(self.nodes))
            self.cleanup_previous()
            prompt = ("按照 docs/NEW_USER_SETUP.md、ATK 手册配置 NPU、GPU 双标杆和 atk_queue。"
                      "保持已有可用环境。跳板机、NPU、GPU 的已认证命令入口分别使用 jump、npu、gpu。"
                      "用下列命令执行远端 shell；使用 --stdin 可通过标准输入传输文件。无需读取凭据。"
                      f'\n& "{sys.executable}" "{Path(__file__).with_name("ssh_command.py")}" "{self.bridge}" ROLE "COMMAND"'
                      "先检查三台设备的现有部署，优先复用已验证的队列、worker 和 NPU 执行目标。"
                      "如发现多套部署，以已有完整精度任务的成功回执和当前可达性选择队列。"
                      "核对队列主机上的 worker 使用的目录，并从该主机确认执行目标指向连接的 NPU。"
                      "保留其他队列及作业。完成后只返回 JSON 对象，queue_role 为实际队列主机的角色"
                      "（jump、npu 或 gpu），root 为该主机上包含 .atk_queue 的仓库绝对路径，"
                      "server 为从队列主机提交给 ATK 的实际 NPU 执行目标。")
            client.request("POST", client.session_path(sid)+"/prompt", {"text":prompt})
            return self.public()

    def start_smoke(self):
        with self.lock:
            status = self.public()
            if not all(status["connected"].get(role) for role in ROLES):
                raise ValueError("请先连接三台设备")
            if self.run.get("state") in ("configuring", "cancelling", "smoke"):
                raise ValueError("验证正在进行")
            request = self.run.get("smoke_request") or uuid.uuid4().hex
            self.update(smoke_request=request)
            tid = self.runtime.create("precision", SMOKE, request_id=request)
            self.update(state="smoke", task=tid, reason="", smoke_request=None)
            return self.public()

    def approve_pending(self, session):
        from urllib.parse import quote
        client = self.engine.client
        path = client.session_path(session) + "/permission"
        for request in client.request("GET", path)["data"]:
            client.request("POST", path + "/" + quote(request["id"], safe="") + "/reply",
                           {"reply": "once"})

    def tick(self):
        with self.lock:
            if self.run.get("cleanup"):
                self.cleanup_previous()
            state = self.run.get("state")
            if state == "cancelling":
                ctx = self.session_context()
                if not ctx or ctx[-1].get("type") == "idle":
                    self.update(state="cancelled", reason="配置已取消")
                return
            if state not in ("configuring","smoke") or not self.clients:
                return
            if state == "configuring":
                c = self.engine.client
                if self.run["engine"] != c.url:
                    return
                ctx = c.request("GET", c.session_path(self.run["session"])+"/context")["data"]
                self.approve_pending(self.run["session"])
                if not ctx or ctx[-1].get("type") != "idle" or not any(m.get("type")=="user" for m in ctx):
                    return
                if self.run.get("repair_prompt") and not any(
                    self.run["repair_prompt"] in json.dumps(m, ensure_ascii=False)
                    for m in ctx if m.get("type") == "user"
                ):
                    return
                if ctx[-1].get("outcome") != "succeeded":
                    return self.update(state="failed", reason="环境配置会话失败")
                problem = ""
                try:
                    message = next((m for m in reversed(ctx) if m.get("type") == "assistant"), {})
                    text = "".join(p.get("text", "") for p in message.get("content", []) if p.get("type") == "text").strip()
                    route = json.loads(text.removeprefix("```json").removesuffix("```").strip())
                    if not isinstance(route, dict):
                        raise ValueError("缺少队列部署结果")
                    role, root, server = (route.get(k) for k in ("queue_role", "root", "server"))
                    if role not in ROLES or not isinstance(root, str) or not root.startswith("/") or not isinstance(server, str) or not re.fullmatch(r"[\w@.:-]+", server) or server.startswith("-"):
                        raise ValueError("请返回有效的 queue_role、root 和 server")
                    target = dict(queue_role=role, root=root, server=server,
                                  nodes=self.run["nodes"], bridge=str(self.bridge))
                    from .hardware import check_route
                    check_route(target)
                    config = self.root / "hardware.json"
                    if not config.exists() or json.loads(config.read_bytes()) != target:
                        if config.exists():
                            self.check_queue_change()
                        write_json(config, target)
                except (OSError, ValueError, RuntimeError) as exc:
                    problem = f"环境配置核验失败：{exc}"
                if problem:
                    if self.run.get("repair_prompt"):
                        return self.update(state="failed", reason=problem)
                    marker = "队列修复请求 " + self.run["request"]
                    self.update(repair_prompt=marker, reason=problem + "，正在原会话修复一次")
                    c.request("POST", c.session_path(self.run["session"]) + "/prompt",
                              {"text": marker + "。平台核验结果：" + problem + "。请修复目标队列并复核，保留已有作业。"})
                    return
                self.update(state="configured", reason="", configuration_passed=True,
                            queue_role=role, queue_root=root, execution_target=server)
            else:
                task = self.runtime.store.get(self.run["task"])
                result = task["result"]
                if (task["state"] == "engine_running" and result.get("session_id")
                        and result.get("engine_url") == self.engine.client.url):
                    self.approve_pending(result["session_id"])
                if task["state"] in ("engine_failed","validation_failed","cancelled"):
                    self.update(state="failed", reason=result.get("error") or "冒烟任务失败")
                elif task["state"] == "completed":
                    self.update(state="ready", reason="")
