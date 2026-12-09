"""SSH transport and ATK comparison parsing for native precision runs."""
from pathlib import Path
import json
import re
import shlex
import time

from . import CONNECT_ENVIRONMENT_HINT


# Prefer checkout tools when installed, otherwise use the host PATH.
QUEUE_PATH = 'PATH="$PWD/.venv/bin:$PATH"'


def require_config(store):
    env = vars(store).get("hardware_environment")
    if env is not None:
        with env.lock:
            if env.run.get("state") in ("configuring", "cancelling"):
                raise ValueError("环境配置正在进行，请稍后再试")
            if not (store.root / "hardware.json").exists():
                return env.discover_route()
            config = read_and_check_config(store)
            env.remember_route(config)
            return config
    return read_and_check_config(store)


def read_and_check_config(store):
    path = store.root / "hardware.json"
    try:
        config = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        raise ValueError("请在平台设置中连接精度测试环境并检查其配置") from exc
    if not isinstance(config, dict) or config.get("queue_role") not in ("jump", "npu", "gpu"):
        raise ValueError("请先在平台设置中完成精度测试环境配置")
    if any(not isinstance(config.get(key), str) or not config[key].strip()
           for key in ("root", "server")):
        raise ValueError("队列配置缺少根目录或执行目标")
    bridge = store.root / "ssh-session.json"
    if config.get("bridge") != str(bridge) or not bridge.is_file():
        raise ValueError(CONNECT_ENVIRONMENT_HINT)
    from .environment import valid_node_roles
    nodes = config.get("nodes")
    if not valid_node_roles(nodes) or config["queue_role"] not in nodes:
        raise ValueError("请重新配置已选设备的队列路径")
    check_route(config)
    return config


def check_route(config):
    from .environment import remote_call
    script = Path(__file__).with_name("queue_probe.py").read_bytes()
    command = QUEUE_PATH + " python3 - check " + shlex.quote(config.get("server", ""))
    try:
        result = json.loads(Queue(config).execute(command, script, timeout=18))
        for role in ("npu", "gpu"):
            current = remote_call(config["bridge"], role, "cat /proc/sys/kernel/random/boot_id", timeout=5)
            if current.decode().strip() != result[role]:
                raise ValueError(role.upper() + " 执行目标与平台连接的设备不同")
        return result
    except (RuntimeError, OSError, EOFError, ValueError, KeyError) as exc:
        raise ValueError("硬件路径检查失败：" + str(exc)) from exc


def case_results(log, ids):
    """Retain observations attributable to this batch, including gaps and ambiguous rows."""
    observed = dict.fromkeys(ids, "missing")
    for block in re.split(r"(?=\|\s*id_\d+\s*\|)", log)[1:]:
        identity = int(re.match(r"\|\s*id_(\d+)", block)[1])
        if identity not in observed:
            continue
        table = block.split("\n[", 1)[0]
        verdicts = re.findall(
            rf"^\|\s*(?:gpu|cpu)_[^|]+\|[^\n]+\|\s*(True|False)\s*\|\s*$", table, re.M
        )
        if observed[identity] != "missing" or len(verdicts) != 1:
            observed[identity] = "ambiguous"
        else:
            observed[identity] = verdicts[0] == "True"
    return observed


class Queue:
    def __init__(self, config):
        self.cfg = config
        self.remote = shlex.quote(config["root"])

    def execute(self, cmd, data=None, timeout=60):
        from .environment import remote_call
        return remote_call(self.cfg["bridge"], self.cfg["queue_role"],
                           "cd " + self.remote + " && " + cmd, data, timeout)

    def read_remote(self, cmd, timeout=60, *, cancelled=None, require_output=False):
        # Reconnect only for read-only operations. Never replay submit after an uncertain response.
        for attempt in range(4):
            if cancelled and cancelled():
                raise ValueError("Evaluation cancelled")
            try:
                output = self.execute(cmd, timeout=timeout)
            except (TimeoutError, ConnectionError, EOFError):
                if attempt == 3:
                    raise
            else:
                if output.strip() or not require_output:
                    return output
                if attempt == 3:
                    raise FileNotFoundError("未找到已结束的 ATK 作业回执")
            time.sleep(2 ** (attempt + 1))
