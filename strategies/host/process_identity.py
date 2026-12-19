"""跨平台进程身份证据与原子 JSON 文件工具（零 Web 框架依赖）。"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import cache
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from time import sleep


class ProcessIdentityChanged(ValueError):
    """同一 PID 已被其他进程实例复用。"""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json_bytes(value) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        allow_nan=False,
        separators=(',', ':'),
    ).encode('utf-8')


def canonical_digest(value) -> str:
    return sha256(canonical_json_bytes(value)).hexdigest()


def atomic_write_json(path: Path, payload, *, fsync: bool = True) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')
    tmp_name = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=f'.{target.name}.', suffix='.tmp', delete=False) as stream:
            tmp_name = stream.name
            stream.write(raw)
            stream.flush()
            if fsync:
                os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp_name, target)
                break
            except OSError as exc:
                if os.name == 'nt' and getattr(exc, 'winerror', None) in (5, 32) and attempt < 4:
                    sleep(0.02 * (attempt + 1))
                    continue
                raise
    finally:
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)


def read_json(path: Path):
    target = Path(path)
    try:
        return json.loads(target.read_bytes())
    except FileNotFoundError:
        return None


def _expected_identity(created: str, expected_created: str | None, raise_on_mismatch: bool) -> bool:
    if expected_created is None or created == expected_created:
        return True
    if raise_on_mismatch:
        raise ProcessIdentityChanged('进程创建时间已变化')
    return False


@cache
def _linux_boot() -> str:
    return Path('/proc/sys/kernel/random/boot_id').read_text(encoding='utf-8').strip()


def _linux_process(pid: int) -> dict | None:
    try:
        raw = Path(f'/proc/{pid}/stat').read_text(encoding='utf-8')
    except (FileNotFoundError, ProcessLookupError):
        return None
    fields = raw.rsplit(')', 1)[1].split()
    return dict(pid=pid, created=f'{_linux_boot()}:{fields[19]}', state=fields[0])


if sys.platform == 'darwin':
    import ctypes

    class _BSDInfo(ctypes.Structure):
        _fields_ = [
            ('flags', ctypes.c_uint32 * 12),
            ('comm', ctypes.c_char * 16),
            ('name', ctypes.c_char * 32),
            ('values', ctypes.c_uint32 * 6),
            ('start_sec', ctypes.c_uint64),
            ('start_usec', ctypes.c_uint64),
        ]

    _libproc = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    _libproc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]

    def _darwin_identity(pid: int) -> dict | None:
        import errno

        info = _BSDInfo()
        size = _libproc.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
        if size == ctypes.sizeof(info):
            return None if info.flags[1] == 5 else dict(pid=pid, created=f'{info.start_sec}:{info.start_usec}')
        error = ctypes.get_errno()
        if error in (0, errno.ESRCH, errno.ENOENT):
            return None
        raise OSError(error, '无法核实进程身份')


if os.name == 'nt':
    import _winapi
    import ctypes
    from ctypes import wintypes as w

    _kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    _get_times = getattr(_kernel, 'GetProcessTimes')
    _get_times.restype = w.BOOL
    _get_times.argtypes = (w.HANDLE, *([ctypes.POINTER(w.FILETIME)] * 4))

    def _windows_identity(pid: int, expected_created: str | None, raise_on_mismatch: bool) -> dict | None:
        try:
            handle = _winapi.OpenProcess(0x1000, False, pid)
        except OSError as error:
            if getattr(error, 'winerror', None) == 87:
                return None
            raise
        try:
            if _winapi.GetExitCodeProcess(handle) != 259:
                return None
            times = [w.FILETIME() for _ in range(4)]
            if not _get_times(handle, *(ctypes.byref(value) for value in times)):
                raise ctypes.WinError(ctypes.get_last_error())
            created = str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)
            if not _expected_identity(created, expected_created, raise_on_mismatch):
                return None
            try:
                waiter = _winapi.OpenProcess(0x00100000, False, pid)
            except OSError as error:
                if getattr(error, 'winerror', None) == 87:
                    return None
                raise
            try:
                status = _winapi.WaitForSingleObject(waiter, 0)
            finally:
                _winapi.CloseHandle(waiter)
            if status == _winapi.WAIT_OBJECT_0:
                return None
            if status != _winapi.WAIT_TIMEOUT:
                raise OSError('无法确认进程是否已退出')
            return dict(pid=pid, created=created)
        finally:
            _winapi.CloseHandle(handle)


def process_identity(pid: int, *, expected_created: str | None = None, raise_on_mismatch: bool = False) -> dict | None:
    if type(pid) is not int or pid <= 0:
        return None
    if os.name == 'nt':
        return _windows_identity(pid, expected_created, raise_on_mismatch)
    if sys.platform.startswith('linux'):
        item = _linux_process(pid)
        record = dict(pid=pid, created=item['created']) if item and item['state'] not in ('Z', 'X') else None
    elif sys.platform == 'darwin':
        record = _darwin_identity(pid)
    else:
        raise OSError('当前操作系统不支持进程身份校验')
    if record and not _expected_identity(record['created'], expected_created, raise_on_mismatch):
        return None
    return record


def current_process_record(run_id: str) -> dict:
    pid = os.getpid()
    ident = process_identity(pid)
    if ident is None:
        raise RuntimeError('无法获取当前策略进程身份')
    return dict(run_id=run_id, pid=pid, process_created=ident['created'])
