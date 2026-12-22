"""Freeze an input and submit that exact file on the ATK queue host."""
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile


def freeze_suite(workspace, suite, job_id):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,199}", job_id):
        raise ValueError("无效的 ATK 作业 ID")
    inputs = workspace / "02_atk_run/atk_input"
    source = workspace / suite
    snapshots = inputs / ".rasbot-submissions"
    if (not source.is_relative_to(inputs) or source.is_relative_to(snapshots)
            or source.resolve() != source or source.suffix.lower() != ".json"):
        raise ValueError("无效的 ATK 用例路径")
    if not source.is_file() or not (workspace / "02_atk_run/atk_run_config.json").is_file():
        raise ValueError(f"分配的工作区缺少配置或用例，请将本地工作区的内容直接同步到 {workspace}")

    with source.open("rb") as stream:
        before = os.fstat(stream.fileno())
        raw = stream.read()
        after = os.fstat(stream.fileno())
    if (not os.path.samestat(after, source.stat()) or before.st_size != len(raw) or after.st_size != len(raw)
            or before.st_mtime_ns != after.st_mtime_ns or before.st_ctime_ns != after.st_ctime_ns):
        raise ValueError("提交时用例文件正在变化，请在同步完成后重试")

    # The receipt binds the job and content digest while retaining the original basename.
    folder = snapshots / job_id / hashlib.sha256(raw).hexdigest()
    if folder.resolve() != folder:
        raise ValueError("用例快照目录指向了其他位置")
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / source.name
    # Publish only complete files, without replacing any earlier submission.
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        draft = Path(tmp) / "suite"
        draft.write_bytes(raw)
        draft.chmod(0o444)
        try:
            if os.name == "nt":
                # Windows rename never replaces an existing target. A hard link
                # would share the read-only attribute with the draft being deleted.
                try:
                    draft.rename(target)
                except OSError:
                    draft.chmod(0o600)
                    raise
            else:
                os.link(draft, target)
        except FileExistsError:
            if target.resolve() != target or target.read_bytes() != raw:
                raise ValueError("已有用例快照与提交内容不符") from None
    return target


def submit(workspace, suite, job_id, server, retries=None, *, pass_fds=()):
    snapshot = freeze_suite(Path(workspace).resolve(), suite, job_id)
    command = ["atk-queue", "submit", "--queue-dir", ".atk_queue", "--server", server, "--job-id", job_id]
    if retries is not None:
        command.extend(["--retries", retries])
    subprocess.run([*command, "--", workspace, str(snapshot)], check=True, pass_fds=pass_fds)


def dispatch(args):
    """Run on the Linux queue host. Serialize closing a workspace with its submissions."""
    import fcntl
    sealing = args[0] == "--seal"
    workspace = args[1] if sealing else args[0]
    gates = Path(".atk_queue") / ".rasbot-submissions"
    gates.mkdir(exist_ok=True)
    gate = gates / hashlib.sha256(workspace.encode()).hexdigest()
    with gate.open("a+b") as handle:
        if sealing:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("busy")
                return
            if not os.fstat(handle.fileno()).st_size:
                handle.write(b"closed")
                handle.flush()
            print("sealed")
            return
        # Parallel submissions share the lock. The CLI inherits it in case SSH
        # disconnects after the child starts but before the receipt is published.
        fcntl.flock(handle, fcntl.LOCK_SH)
        if os.fstat(handle.fileno()).st_size:
            raise ValueError("任务已停止或进入验收，不能继续提交")
        submit(*args, pass_fds=(handle.fileno(),))


if __name__ == "__main__":
    try:
        dispatch(sys.argv[1:])
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
