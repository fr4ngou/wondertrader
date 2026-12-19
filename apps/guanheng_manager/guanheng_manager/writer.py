"""将原生 Writer 绑定到包装进程的生命周期与工作区锁。"""

import ctypes
import os
import signal
import subprocess
import sys
from pathlib import Path


def _library_path(cwd, original):
    # glibc 优先使用 LD_LIBRARY_PATH。移除空项，避免其他目录中的旧 SDK 抢先于本次部署。
    return os.pathsep.join([cwd, *(p for p in original.split(os.pathsep) if p and p != cwd)])


def _exec_writer(owner, command):
    # 在独立 Python 进程中设置父进程退出信号，避免在多线程父进程的 fork 后运行 Python。
    if sys.platform == 'linux':
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), '无法设置 Writer 的父进程退出信号')
    if os.getppid() != owner:
        raise RuntimeError('采集进程已退出')
    if sys.platform == 'linux':
        os.environ['LD_LIBRARY_PATH'] = _library_path(os.getcwd(), os.environ.get('LD_LIBRARY_PATH', ''))
    os.execvp(command[0], command)


class PosixWriter:
    def __init__(self, command, cwd, lock, register):
        argv = [sys.executable, '-B', str(Path(__file__).resolve()), str(os.getpid()), *command]
        self.child = subprocess.Popen(argv, cwd=cwd, start_new_session=True, pass_fds=(lock.fileno(),))
        self.pid = self.child.pid
        try:
            register(self.pid)
        except BaseException:
            self.stop()
            raise

    def alive(self):
        return self.child.poll() is None

    def stop(self):
        if not self.alive():
            return
        try:
            os.killpg(self.pid, signal.SIGTERM)
            self.child.wait(timeout=12)
        except ProcessLookupError:
            self.child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            os.killpg(self.pid, signal.SIGKILL)
            self.child.wait(timeout=5)


class WindowsWriter:
    """每次启动创建独立 Job，无可继承句柄；原生入口登记后才恢复。"""

    def __init__(self, command, cwd, _lock, register):
        from ctypes import wintypes as w

        class StartupInfo(ctypes.Structure):
            _fields_ = [('cb', w.DWORD), ('lpReserved', w.LPWSTR), ('lpDesktop', w.LPWSTR), ('lpTitle', w.LPWSTR),
                        *[(field, w.DWORD) for field in ('x', 'y', 'xs', 'ys', 'xc', 'yc', 'fill', 'flags')],
                        ('show', w.WORD), ('reserved_size', w.WORD), ('reserved', ctypes.c_void_p),
                        ('stdin', w.HANDLE), ('stdout', w.HANDLE), ('stderr', w.HANDLE)]

        class ProcessInfo(ctypes.Structure):
            _fields_ = [('process', w.HANDLE), ('thread', w.HANDLE), ('pid', w.DWORD), ('tid', w.DWORD)]

        class BasicLimit(ctypes.Structure):
            _fields_ = [('process_time', ctypes.c_longlong), ('job_time', ctypes.c_longlong),
                        ('flags', w.DWORD), ('min_working', ctypes.c_size_t), ('max_working', ctypes.c_size_t),
                        ('active', w.DWORD), ('affinity', ctypes.c_size_t), ('priority', w.DWORD), ('schedule', w.DWORD)]

        class ExtendedLimit(ctypes.Structure):
            _fields_ = [('basic', BasicLimit), ('io', ctypes.c_ulonglong * 6), ('memory', ctypes.c_size_t * 4)]

        kernel = self.kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateJobObjectW.argtypes, kernel.CreateJobObjectW.restype = [ctypes.c_void_p, w.LPCWSTR], w.HANDLE
        kernel.SetInformationJobObject.argtypes = [w.HANDLE, ctypes.c_int, ctypes.c_void_p, w.DWORD]
        kernel.CloseHandle.argtypes = [w.HANDLE]
        kernel.TerminateProcess.argtypes = [w.HANDLE, w.UINT]
        kernel.WaitForSingleObject.argtypes, kernel.WaitForSingleObject.restype = [w.HANDLE, w.DWORD], w.DWORD
        kernel.ResumeThread.argtypes, kernel.ResumeThread.restype = [w.HANDLE], w.DWORD
        kernel.GenerateConsoleCtrlEvent.argtypes = [w.DWORD, w.DWORD]
        kernel.CreateProcessW.argtypes = [w.LPCWSTR, w.LPWSTR, ctypes.c_void_p, ctypes.c_void_p, w.BOOL,
                                          w.DWORD, ctypes.c_void_p, w.LPCWSTR, ctypes.POINTER(StartupInfo),
                                          ctypes.POINTER(ProcessInfo)]

        def checked(result):
            if not result:
                raise ctypes.WinError(ctypes.get_last_error())
            return result

        self.job = checked(kernel.CreateJobObjectW(None, None))
        self.process = None
        limits = ExtendedLimit()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        started = ProcessInfo()
        startup = StartupInfo(cb=ctypes.sizeof(StartupInfo))
        try:
            checked(kernel.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits)))
            # PROC_THREAD_ATTRIBUTE_JOB_LIST 由系统在创建时完成绑定，防止包装在挂起窗口死亡
            # 时留下未绑定的进程。保留 CREATE_SUSPENDED，在登记完成后恢复第一条指令。
            class StartupEx(ctypes.Structure):
                _fields_ = [('basic', StartupInfo), ('attributes', ctypes.c_void_p)]

            kernel.InitializeProcThreadAttributeList.argtypes = [
                ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.POINTER(ctypes.c_size_t)]
            kernel.UpdateProcThreadAttribute.argtypes = [ctypes.c_void_p, w.DWORD, ctypes.c_size_t, ctypes.c_void_p,
                                                         ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p]
            kernel.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
            size = ctypes.c_size_t()
            kernel.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
            attributes = ctypes.create_string_buffer(size.value)
            checked(kernel.InitializeProcThreadAttributeList(attributes, 1, 0, ctypes.byref(size)))
            try:
                handles = (w.HANDLE * 1)(self.job)
                checked(kernel.UpdateProcThreadAttribute(attributes, 0, 0x0002000D, handles,
                                                         ctypes.sizeof(handles), None, None))
                extended = StartupEx(startup, ctypes.cast(attributes, ctypes.c_void_p))
                extended.basic.cb = ctypes.sizeof(extended)
                args = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
                flags = 0x80004 | subprocess.CREATE_NEW_PROCESS_GROUP
                checked(kernel.CreateProcessW(command[0], args, None, None, False, flags, None, str(cwd),
                                              ctypes.cast(ctypes.byref(extended), ctypes.POINTER(StartupInfo)),
                                              ctypes.byref(started)))
            finally:
                kernel.DeleteProcThreadAttributeList(attributes)
            self.process, self.pid = started.process, started.pid
            register(self.pid)
            if kernel.ResumeThread(started.thread) == 0xffffffff:
                raise ctypes.WinError(ctypes.get_last_error())
        except BaseException:
            if started.process:
                kernel.TerminateProcess(started.process, 1)
                kernel.WaitForSingleObject(started.process, 5000)
                kernel.CloseHandle(started.process)
            kernel.CloseHandle(self.job)
            raise
        finally:
            if started.thread:
                kernel.CloseHandle(started.thread)

    def alive(self):
        if self.process is None:
            return False
        result = self.kernel.WaitForSingleObject(self.process, 0)
        if result not in (0, 258):
            raise ctypes.WinError(ctypes.get_last_error())
        return result == 258

    def stop(self):
        if self.process is None:
            return
        kernel = self.kernel
        try:
            try:
                if self.alive():
                    kernel.GenerateConsoleCtrlEvent(1, self.pid)  # CTRL_BREAK_EVENT
                    kernel.WaitForSingleObject(self.process, 12000)
            finally:
                job, self.job = self.job, None
                kernel.CloseHandle(job)
            if kernel.WaitForSingleObject(self.process, 5000) != 0:
                raise RuntimeError('无法核实原生 Writer 已退出')
        finally:
            process, self.process = self.process, None
            kernel.CloseHandle(process)


Writer = WindowsWriter if os.name == 'nt' else PosixWriter


if __name__ == '__main__':
    _exec_writer(int(sys.argv[1]), sys.argv[2:])
