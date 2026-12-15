"""Read-only Linux queue probe, sent to the queue host on standard input."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path


def worker_args():
    lock = Path(".atk_queue/worker.lock")
    if lock.is_file():
        st = lock.stat()
        for line in Path("/proc/locks").read_text().splitlines():
            parts = line.split()
            if parts[1:4] != ["FLOCK", "ADVISORY", "WRITE"]:
                continue
            major, minor, inode = parts[5].split(":")
            if (int(major, 16), int(minor, 16), int(inode)) == (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino):
                return Path("/proc", parts[4], "cmdline").read_bytes().decode().split("\0")
    raise ValueError("指定队列没有持锁 worker")


def discover():
    roots = set()
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            args = (proc / "cmdline").read_bytes().decode().split("\0")
            if "worker" not in args or not any(Path(a).name == "atk-queue" for a in args):
                continue
            directory = args[args.index("--queue-dir")+1] if "--queue-dir" in args else ".atk_queue"
            queue = (proc / "cwd" / directory).resolve()
            if queue.name == ".atk_queue":
                roots.add(str(queue.parent))
        except (OSError, UnicodeError, IndexError):
            continue
    return sorted(roots)


def boot_id(target):
    if not isinstance(target, str) or not re.fullmatch(r"[\w@.:-]+", target) or target.startswith("-"):
        raise ValueError("无效的设备目标")
    if target.split("@")[-1] in ("localhost", "127.0.0.1", "::1"):
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    return subprocess.check_output(["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                                    "-o", "ConnectTimeout=4", target, "cat /proc/sys/kernel/random/boot_id"],
                                   timeout=6).decode().strip()


def has_completed_suite(server):
    for path in Path(".atk_queue/completed").glob("*.json"):
        try:
            job = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        if not isinstance(job, dict):
            continue
        suite = job.get("test_suite_json")
        if not isinstance(suite, str) or not suite.startswith("02_atk_run/atk_input/") or not suite.lower().endswith(".json"):
            continue
        if suite.startswith("02_atk_run/atk_input/.rasbot-submissions/"):
            match = re.fullmatch(r"02_atk_run/atk_input/\.rasbot-submissions/([^/]+)/[0-9a-f]{64}/[^/]+", suite)
            if not match or match[1] != job.get("job_id"):
                continue
        if job.get("server") == server and job.get("status") == "completed" and job.get("result_exit_code") == 0:
            return True
    return False


def check(expected):
    if sys.version_info < (3, 9):
        raise ValueError(f"队列取证需要 Python 3.9 或更高版本，当前为 {sys.executable} ({sys.version.split()[0]})")
    args = worker_args()
    if not shutil.which("atk-queue"):
        raise ValueError("队列节点找不到 atk-queue")
    subprocess.run(["atk-queue", "--help"], stdout=subprocess.DEVNULL, check=True, timeout=5)
    try:
        import tomllib
    except ImportError:
        import tomli as tomllib
    with open("atk_queue/atk_queue.toml", "rb") as f:
        config = tomllib.load(f)
    server = args[args.index("--server")+1] if "--server" in args else config["queue"]["npu_server"]
    if expected and server != expected:
        raise ValueError("worker 的 NPU 目标与保存的路由不一致")
    return dict(server=server, npu=boot_id(server), gpu=boot_id(config["gpu"]["server"]),
                proven=not expected and has_completed_suite(server))


if __name__ == "__main__":
    try:
        print(json.dumps(discover() if sys.argv[1] == "discover" else check(sys.argv[2])))
    except Exception as exc:
        sys.exit(str(exc))
