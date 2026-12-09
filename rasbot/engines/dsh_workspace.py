"""Prepare the task directory for DSH's Windows sandbox integrity label."""
import csv
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import re
import subprocess


def can_write_owner(directory):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    open_dir = kernel.CreateFileW
    open_dir.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    open_dir.restype = wintypes.HANDLE
    # WRITE_OWNER, share read/write/delete, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS.
    handle = open_dir(str(directory), 0x80000, 7, None, 3, 0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error == 5:
            return False
        raise ctypes.WinError(error)
    kernel.CloseHandle(wintypes.HANDLE(handle))
    return True


def prepare(store_root, directory):
    if (directory.parent.parent != store_root / 'runs' or directory.name != 'execution'
            or directory.resolve(strict=True) != directory or not directory.is_dir()):
        raise ValueError('DSH 权限准备需要当前任务的独立执行目录')
    if can_write_owner(directory):
        return
    system32 = Path(os.environ['SystemRoot']) / 'System32'
    user = subprocess.check_output([system32 / 'whoami.exe', '/user', '/fo', 'csv', '/nh'])
    _, sid = next(csv.reader(user.decode('oem').splitlines()))
    if not re.fullmatch(r'S-1-(?:\d+-)*\d+', sid):
        raise ValueError('无法确定 DSH 执行用户的 SID')
    # No inheritance flags or recursion: only this user on this directory.
    result = subprocess.run([system32 / 'icacls.exe', directory, '/grant', f'*{sid}:(WO)'],
                            capture_output=True)
    if result.returncode or not can_write_owner(directory):
        detail = (result.stderr or result.stdout).decode('oem', errors='replace').strip()
        raise RuntimeError(f'DSH 无法为本次执行目录准备 WRITE_OWNER 权限：{directory} {detail}')
