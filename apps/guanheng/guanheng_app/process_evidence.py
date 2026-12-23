"""OS process identities and per-job process containment."""
from functools import cache
import os
from pathlib import Path
import signal
import subprocess
import sys


def _process_rows(session):
    if sys.platform.startswith('linux'):
        for child in Path('/proc').iterdir():
            if not child.name.isdigit():
                continue
            item = _linux_process(int(child.name))
            if item and item['session'] == session and item['state'] not in ('Z', 'X'):
                yield item
        return
    if sys.platform == 'darwin':
        yield from _darwin_session(session)
        return
    raise OSError('Process groups are unsupported on this operating system')


@cache
def _linux_boot():
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def _linux_process(pid):
    try:
        raw = Path(f'/proc/{pid}/stat').read_text()
    except (FileNotFoundError, ProcessLookupError):
        return None
    fields = raw.rsplit(')', 1)[1].split()
    return dict(pid=pid, created=f'{_linux_boot()}:{fields[19]}', group=int(fields[2]), session=int(fields[3]),
                state=fields[0])


class ProcessIdentityChanged(ValueError):
    """The PID belongs to a different process incarnation."""


def _expected_identity(created, expected_created, raise_on_mismatch):
    if expected_created is None or created == expected_created:
        return True
    if raise_on_mismatch:
        raise ProcessIdentityChanged('Process creation time changed')
    return False


def identity(pid, *, expected_created=None, raise_on_mismatch=False):
    if os.name == 'nt':
        return _windows_identity(pid, expected_created, raise_on_mismatch)
    if sys.platform.startswith('linux'):
        item = _linux_process(pid)
        record = dict(pid=pid, created=item['created']) if item and item['state'] not in ('Z', 'X') else None
    elif sys.platform == 'darwin':
        record = _darwin_identity(pid)
    else:
        raise OSError('Process identity is unsupported on this operating system')
    if record and not _expected_identity(record['created'], expected_created, raise_on_mismatch):
        return None
    return record


def readers_stopped(work, *, probe=identity):
    from .job_publication import read

    # Independent CLI launches may have a different state root. The storage
    # root is shared by all Readers, including processes not owned by WatchDog.
    directory = work / 'strategy-readers'
    if directory.is_symlink() or directory.is_junction():
        return False
    try:
        entries = list(directory.iterdir())
    except FileNotFoundError:
        return True
    for path in entries:
        if path.suffix != '.json':
            continue
        if path.is_symlink():
            return False
        record = read(path)
        if record is None:
            continue
        pid, created = record.get('pid'), record.get('process_created')
        if (record.get('reader_id', record.get('run_id')) != path.stem or type(pid) is not int
                or not 0 < pid < 2**31 or not isinstance(created, str) or not created):
            return False
        if probe(pid, expected_created=created) is not None:
            return False
        path.unlink(missing_ok=True)
    return True


def match(record):
    if record is None:
        return False
    if os.name == 'nt':
        observed = identity(record['pid'], expected_created=record['created'])
    else:
        observed = identity(record['pid'])
    return observed == {key: record[key] for key in ('pid', 'created')}


def members(record):
    """Return confirmed live process groups, and refuse reused or unverifiable groups."""
    if os.name == 'nt':
        return {'job'} if _job_active(record['job']) or match(record) else set()
    leader = identity(record['pid'])
    if leader is not None and leader['created'] != record['created']:
        # A new session leader cannot belong to the old job.
        return set()
    if sys.platform.startswith('linux'):
        if not record['created'].startswith(_linux_boot() + ':'):
            return set()
    return {item['group'] for item in _process_rows(record['pid'])}


def session_has_children(leader):
    return any(item['pid'] != leader for item in _process_rows(leader))


def signal_engine(record, *, force, witnesses=None):
    groups = members(record)
    if os.name == 'nt':
        if groups and force:
            _terminate_job(record['job'])
        elif groups and match(record):
            _console_break(1, record['pid'])
        return
    reason = signal.SIGKILL if force else signal.SIGTERM
    if not groups:
        return
    # The session number alone cannot prove ownership after the leader exits.
    # Keep confirmed descendants for this pass and, if supplied, later escalation.
    witnesses = {} if witnesses is None else witnesses
    rows = list(_process_rows(record['pid']))
    groups.intersection_update(row['group'] for row in rows)
    if not groups:
        return
    if match(record):
        witnesses.update({row['pid']: dict(pid=row['pid'], created=row['created']) for row in rows})
    elif not witnesses:
        raise ValueError('Cannot signal a leaderless session without verified children')
    for group in sorted(groups, key=lambda group: (group == record['pid'], group)):
        if not match(record) and not any(
                row['group'] == group and witnesses.get(row['pid'])
                and match(witnesses[row['pid']]) for row in rows):
            if group in members(record):
                raise ValueError('Process group no longer has a verified owner')
            continue
        try:
            os.killpg(group, reason)
        except ProcessLookupError:
            pass


if sys.platform == 'darwin':
    import ctypes

    class _BSDInfo(ctypes.Structure):
        _fields_ = [('flags', ctypes.c_uint32 * 12), ('comm', ctypes.c_char * 16),
                    ('name', ctypes.c_char * 32), ('values', ctypes.c_uint32 * 6),
                    ('start_sec', ctypes.c_uint64), ('start_usec', ctypes.c_uint64)]

    _libproc = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True)
    _libproc.proc_pidinfo.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64,
                                    ctypes.c_void_p, ctypes.c_int]
    _libproc.proc_listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]

    def _darwin_identity(pid):
        import errno
        info = _BSDInfo()
        size = _libproc.proc_pidinfo(pid, 3, 0, ctypes.byref(info), ctypes.sizeof(info))
        if size == ctypes.sizeof(info):
            return None if info.flags[1] == 5 else dict(pid=pid, created=f'{info.start_sec}:{info.start_usec}')
        error = ctypes.get_errno()
        if error in (0, errno.ESRCH, errno.ENOENT):
            return None
        raise OSError(error, 'Cannot verify process identity')

    def _darwin_session(session):
        capacity = 64
        while True:
            rows = (ctypes.c_int * capacity)()
            size = _libproc.proc_listpids(1, 0, rows, ctypes.sizeof(rows))  # PROC_ALL_PIDS
            if size < 0:
                raise OSError(ctypes.get_errno(), 'Cannot verify process session')
            if size < ctypes.sizeof(rows):
                break
            capacity *= 2
        for pid in rows[:size // ctypes.sizeof(ctypes.c_int)]:
            if not pid:
                continue
            try:
                if os.getsid(pid) != session:
                    continue
                observed = _darwin_identity(pid)
                if observed is not None:
                    group = os.getpgid(pid)
                    if os.getsid(pid) == session:
                        yield dict(observed, group=group)
            except ProcessLookupError:
                continue


def _windows_identity(pid, expected_created, raise_on_mismatch):
    try:
        handle = _winapi.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    except OSError as error:
        if error.winerror == 87:  # ERROR_INVALID_PARAMETER
            return None
        raise
    try:
        if _winapi.GetExitCodeProcess(handle) != 259:  # STILL_ACTIVE
            return None
        times = [w.FILETIME() for _ in range(4)]
        if not _get_times(handle, *(ctypes.byref(value) for value in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        created = str(times[0].dwHighDateTime << 32 | times[0].dwLowDateTime)
        if not _expected_identity(created, expected_created, raise_on_mismatch):
            return None
        # 259 也可以是真实退出码。保留查询句柄，等待句柄仍指向同一个进程对象。
        waiter = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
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


if os.name == 'nt':
    import ctypes
    from ctypes import wintypes as w
    import _winapi

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)

    class _Limits(ctypes.Structure):
        _fields_ = [('per_process_time', ctypes.c_int64), ('per_job_time', ctypes.c_int64),
                    ('flags', w.DWORD), ('min_working', ctypes.c_size_t), ('max_working', ctypes.c_size_t),
                    ('active_limit', w.DWORD), ('affinity', ctypes.c_size_t), ('priority', w.DWORD),
                    ('scheduling', w.DWORD)]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [('basic', _Limits), ('io', ctypes.c_uint64 * 6), ('memory', ctypes.c_size_t * 4)]

    class _Accounting(ctypes.Structure):
        _fields_ = [('times', ctypes.c_int64 * 4), ('faults', w.DWORD), ('total', w.DWORD),
                    ('active', w.DWORD), ('terminated', w.DWORD)]

    def _api(name, result, *arguments):
        function = getattr(kernel, name)
        function.restype = result
        function.argtypes = arguments
        return function

    _create_job = _api('CreateJobObjectW', w.HANDLE, w.LPVOID, w.LPCWSTR)
    _open_job = _api('OpenJobObjectW', w.HANDLE, w.DWORD, w.BOOL, w.LPCWSTR)
    _set_job = _api('SetInformationJobObject', w.BOOL, w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD)
    _query_job = _api('QueryInformationJobObject', w.BOOL, w.HANDLE, ctypes.c_int,
                      w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD))
    _assign_job = _api('AssignProcessToJobObject', w.BOOL, w.HANDLE, w.HANDLE)
    _kill_job = _api('TerminateJobObject', w.BOOL, w.HANDLE, w.UINT)
    _resume = _api('ResumeThread', w.DWORD, w.HANDLE)
    _get_times = _api('GetProcessTimes', w.BOOL, w.HANDLE, *([ctypes.POINTER(w.FILETIME)] * 4))
    _console_break = _api('GenerateConsoleCtrlEvent', w.BOOL, w.DWORD, w.DWORD)

    def bind_worker_lifetime():
        """独立采集进程持有匿名作业至进程退出，连同其只读 SDK 子进程一起回收。"""
        job = _create_job(None, None)
        if not job:
            raise ctypes.WinError(ctypes.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if (not _set_job(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
                or not _assign_job(job, _winapi.GetCurrentProcess())):
            error = ctypes.get_last_error()
            _winapi.CloseHandle(job)
            raise ctypes.WinError(error)
        # 不继承、不提前关闭该句柄。系统关闭进程句柄表时才结束作业。

    def _job_active(name):
        handle = _open_job(0x4, False, name)
        if not handle:
            error = ctypes.get_last_error()
            if error == 2:
                return False
            raise ctypes.WinError(error)
        try:
            accounting = _Accounting()
            if not _query_job(handle, 1, ctypes.byref(accounting), ctypes.sizeof(accounting), None):
                raise ctypes.WinError(ctypes.get_last_error())
            return accounting.active != 0
        finally:
            _winapi.CloseHandle(handle)

    def _terminate_job(name):
        handle = _open_job(0x8, False, name)
        if not handle:
            error = ctypes.get_last_error()
            if error == 2:
                return
            raise ctypes.WinError(error)
        try:
            if not _kill_job(handle, 1):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            _winapi.CloseHandle(handle)

    class WindowsEngine:
        def __init__(self, argv, name, persist):
            import msvcrt
            self.job = _create_job(None, name)
            if not self.job:
                raise ctypes.WinError(ctypes.get_last_error())
            self.handle = None
            thread = None
            try:
                limits = _ExtendedLimits()
                limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                if not _set_job(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
                    raise ctypes.WinError(ctypes.get_last_error())
                with open(os.devnull, 'rb') as stdin:
                    source = [msvcrt.get_osfhandle(item.fileno()) for item in (stdin, sys.stdout, sys.stderr)]
                    handles = []
                    try:
                        for handle in source:
                            handles.append(_winapi.DuplicateHandle(_winapi.GetCurrentProcess(), handle,
                                                                   _winapi.GetCurrentProcess(), 0, True, 2))
                        startup = subprocess.STARTUPINFO(dwFlags=subprocess.STARTF_USESTDHANDLES,
                                                         hStdInput=handles[0], hStdOutput=handles[1],
                                                         hStdError=handles[2], lpAttributeList={'handle_list': handles})
                        self.handle, thread, self.pid, _ = _winapi.CreateProcess(
                            argv[0], subprocess.list2cmdline(argv), None, None, True,
                            0x4 | subprocess.CREATE_NEW_PROCESS_GROUP | 0x80000, None, None, startup)
                    finally:
                        for handle in handles:
                            _winapi.CloseHandle(handle)
                if not _assign_job(self.job, self.handle):
                    raise ctypes.WinError(ctypes.get_last_error())
                persist(dict(identity(self.pid), job=name))
                if _resume(thread) == 0xffffffff:
                    raise ctypes.WinError(ctypes.get_last_error())
            except BaseException:
                try:
                    if self.handle:
                        _winapi.TerminateProcess(self.handle, 1)
                finally:
                    self.close()
                raise
            finally:
                if thread:
                    _winapi.CloseHandle(thread)

        def poll(self):
            if _winapi.WaitForSingleObject(self.handle, 0) == _winapi.WAIT_OBJECT_0:
                return _winapi.GetExitCodeProcess(self.handle)
            return None

        def close(self):
            _winapi.CloseHandle(self.job)
            if self.handle:
                _winapi.CloseHandle(self.handle)
