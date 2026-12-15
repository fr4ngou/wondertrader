"""受管基础服务的进程身份、探活和守护。"""

from dataclasses import dataclass
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
from threading import Event, RLock, Thread
from time import monotonic

from .state import ROOT, SERVICES, read, write


def observation_owner(root, launcher, worker):
    if type(worker) is not int or worker < 1:
        return False
    if launcher == worker:
        return True
    try:
        record = read(root / 'cache/observation-worker.json')
    except (OSError, ValueError):
        return False
    return (isinstance(record, dict)
            and record.get('launcher') == launcher and record.get('worker') == worker
            and bool(record.get('launcher_birth')) and bool(record.get('worker_birth'))
            and process_identity(launcher) == record['launcher_birth']
            and process_identity(worker) == record['worker_birth'])


def process_identity(pid):
    if type(pid) is not int or pid < 1:
        return None
    if os.name == 'nt':
        import ctypes
        from ctypes import wintypes as w

        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        kernel.OpenProcess.restype = w.HANDLE
        kernel.GetProcessTimes.argtypes = [w.HANDLE, *([ctypes.POINTER(w.FILETIME)] * 4)]
        kernel.CloseHandle.argtypes = [w.HANDLE]
        kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
        kernel.WaitForSingleObject.restype = w.DWORD
        handle = kernel.OpenProcess(0x00101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not handle:
            if ctypes.get_last_error() != 87:  # ERROR_INVALID_PARAMETER after exit
                raise OSError('无法核实受管进程身份')
            return None
        try:
            result = kernel.WaitForSingleObject(handle, 0)
            if result == 0:
                return None
            if result != 258:
                raise OSError('无法核实受管进程状态')
            creation, exit_time, system, user = (w.FILETIME() for _ in range(4))
            if not kernel.GetProcessTimes(handle, creation, exit_time, system, user):
                raise ctypes.WinError(ctypes.get_last_error())
            return str((creation.dwHighDateTime << 32) | creation.dwLowDateTime)
        finally:
            kernel.CloseHandle(handle)
    if sys.platform == 'linux':
        try:
            raw = (Path('/proc') / str(pid) / 'stat').read_text()
        except (FileNotFoundError, ProcessLookupError):
            return None
        fields = raw.rsplit(')', 1)[1].split()
        if fields[0] == 'Z':
            return None
        boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
        return f'{boot}/{fields[19]}'
    probe = subprocess.run(['ps', '-p', str(pid), '-o', 'state=,lstart='], capture_output=True,
                           text=True, timeout=2, env=os.environ | {'LC_ALL': 'C'})
    result = probe.stdout.strip()
    if not result:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return None
        raise OSError('无法核实受管进程身份')
    return result.split(maxsplit=1)[1] if result and not result.startswith('Z') else None


class RequestError(RuntimeError):
    def __init__(self, status):
        super().__init__(f'本机服务请求失败（HTTP {status}）')
        self.status = status


def loopback_http(port, method, route, token=None, data=None, timeout=3):
    conn = HTTPConnection('127.0.0.1', port, timeout=timeout)
    headers = {'Accept': 'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    try:
        if data is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(data).encode()
        conn.request(method, route, body=data, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise RequestError(response.status)
        if route == '/health':
            return {}
        raw = response.read(1_048_577)
        if len(raw) > 1_048_576:
            raise ValueError('内部活动清单超出限制')
        return json.loads(raw)
    finally:
        conn.close()


@dataclass
class Unit:
    wanted: bool = False
    state: str = 'stopped'
    reason: str = ''
    pid: int | None = None
    birth: str | None = None
    version: int | None = None
    failures: int = 0
    retry_at: float = 0
    healthy_at: float = 0
    started_at: float = 0
    process: subprocess.Popen | None = None


class Guardian:
    def __init__(self, root, private, spec, probe, autostart, *, services=SERVICES, registry="services.json"):
        self.root, self.private = root, private
        self.spec, self.probe = spec, probe
        self.services = services
        self.units = {name: Unit(wanted=name in autostart) for name in services}
        self.lock = RLock()
        self.stop_event = Event()
        self.thread = Thread(target=self._run, name='guanheng-guardian', daemon=True)
        self.files = private / registry
        if self.files.exists():
            existing = read(self.files)
            for name, unit in self.units.items():
                saved = existing.get(name, {})
                if saved:
                    unit.wanted = saved['wanted']
                    unit.pid = saved.get('pid')
                    unit.birth = saved.get('created_at')
                    unit.version = saved.get('version')
                    unit.failures = saved.get('failures', 0)
                    if unit.wanted and unit.failures >= 5:
                        unit.state = 'circuit_open'
                    elif not unit.wanted and unit.pid:
                        unit.state, unit.reason = 'stop_timeout', '上次停止尚未核实'
        self.tuning = {'guardian_base_seconds': 2, 'guardian_max_seconds': 60, 'guardian_healthy_seconds': 60}

    def _save(self):
        write(self.files, {name: {'wanted': unit.wanted, 'pid': unit.pid, 'created_at': unit.birth,
                                  'version': unit.version, 'failures': unit.failures}
                           for name, unit in self.units.items()}, private=True)

    def snapshot(self):
        with self.lock:
            return {name: {'state': unit.state, 'reason': unit.reason, 'pid': unit.pid,
                           'config_version': unit.version, 'desired': unit.wanted,
                           'retry_in_seconds': max(0, int(unit.retry_at - monotonic())),
                           'failures': unit.failures} for name, unit in self.units.items()}

    def _run(self):
        while not self.stop_event.is_set():
            for name in self.services:
                if self.stop_event.is_set():
                    break
                try:
                    self.tick(name)
                except Exception as exc:
                    with self.lock:
                        self.units[name].reason = f'守护状态核验失败 ({type(exc).__name__})'
            self.stop_event.wait(1)

    def _failed(self, unit, reason):
        unit.pid = unit.birth = unit.process = unit.version = None
        unit.healthy_at = 0
        unit.failures += 1
        unit.reason = reason
        if unit.failures >= 5:
            unit.state = 'circuit_open'
        else:
            unit.state = 'backoff'
            unit.retry_at = monotonic() + min(self.tuning['guardian_base_seconds'] * 2 ** (unit.failures - 1),
                                               self.tuning['guardian_max_seconds'])
        self._save()

    def _spawn(self, name, unit):
        specification = self.spec(name)
        if len(specification) == 2:
            unit.state, unit.reason = specification
            if unit.state in ('disabled', 'unconfigured'):
                unit.wanted = False
                self._save()
            return
        version, command, cwd, env = specification
        kwargs = {'start_new_session': True}
        if os.name == 'nt':
            startup = subprocess.STARTUPINFO()
            startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startup.wShowWindow = subprocess.SW_HIDE
            kwargs = {'creationflags': subprocess.CREATE_NEW_CONSOLE, 'startupinfo': startup}
        try:
            with (self.root / 'logs' / f'{name}.log').open('ab') as log:
                child = subprocess.Popen(command, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                         stderr=subprocess.STDOUT, **kwargs)
        except OSError:
            self._failed(unit, '无法启动受管程序，请检查本地路径和日志')
            return
        unit.process = child
        unit.pid, unit.version = child.pid, version
        try:
            unit.birth = process_identity(child.pid)
        except (OSError, subprocess.SubprocessError):
            unit.state, unit.reason = 'unknown', '无法确认进程身份'
            self._save()
            return
        if not unit.birth:
            self._failed(unit, '进程在登记前退出，请检查日志')
            return
        unit.started_at = monotonic()
        unit.state, unit.reason = 'starting', ''
        self._save()

    def _live(self, unit):
        # 没有权限读取身份时保留原登记，不能启动第二个进程或向旧 PID 发信号。
        if unit.pid is None or (unit.process and unit.process.poll() is not None):
            return False
        try:
            birth = process_identity(unit.pid)
        except (OSError, subprocess.SubprocessError):
            return None
        if birth is None:
            return False
        if not unit.birth:
            if not unit.process or unit.process.poll() is not None:
                return None
            # 仅当前管理器保留原始子进程句柄时，才可补记首次查询遗漏的创建时间。
            unit.birth = birth
            self._save()
        return birth == unit.birth

    def tick(self, name):
        with self.lock:
            unit = self.units[name]
            if unit.pid is not None:
                live = self._live(unit)
                if live is None:
                    unit.state, unit.reason = 'unknown', '无法确认进程身份'
                    return
                if live:
                    if not unit.wanted:
                        if unit.state != 'stopping':
                            unit.state = 'stop_timeout'
                        return
                    try:
                        state, reason = self.probe(name, unit.version, unit.pid)
                    except Exception:
                        state, reason = 'degraded', '服务未报告就绪，请检查运行日志'
                    if unit.started_at and not unit.healthy_at and monotonic() - unit.started_at < 12:
                        if state in ('degraded', 'unknown', 'waiting') and name != 'collection':
                            state, reason = 'starting', '正在核验服务状态'
                    elif name == 'observation' and state in ('waiting', 'unknown'):
                        state, reason = 'degraded', '未收到当前进程的心跳，请检查市场观察日志'
                    unit.state, unit.reason = state, reason
                    if state == 'ready':
                        unit.healthy_at = unit.healthy_at or monotonic()
                        if unit.failures and monotonic() - unit.healthy_at >= self.tuning['guardian_healthy_seconds']:
                            unit.failures = 0
                            self._save()
                    else:
                        unit.healthy_at = 0
                    return
                if unit.wanted:
                    self._failed(unit, '进程已退出，请检查日志')
                else:
                    unit.pid = unit.birth = unit.process = unit.version = None
                    unit.state, unit.reason = 'stopped', ''
                    self._save()
                return
            if unit.wanted and unit.state != 'circuit_open' and unit.retry_at <= monotonic():
                try:
                    self._spawn(name, unit)
                except (OSError, ValueError, RuntimeError, KeyError) as error:
                    self._failed(unit, str(error))

    def start(self, name):
        with self.lock:
            unit = self.units[name]
            unit.wanted = True
            if unit.pid is None:
                unit.state, unit.reason = 'starting', ''
                unit.failures = 0
                unit.retry_at = 0
            self._save()

    def stop(self, name, timeout=20):
        with self.lock:
            unit = self.units[name]
            unit.wanted = False
            self._save()
            live = self._live(unit)
            if live is False:
                self.units[name] = Unit()
                self._save()
                return True
            if live is None:
                unit.state, unit.reason = 'unknown', '无法确认进程身份'
                return False
            unit.state, unit.reason = 'stopping', ''
            pid, birth = unit.pid, unit.birth
            if name == 'collection':
                from .collection import locations

                config = read(self.root / 'config' / str(unit.version) / 'collection.json')
                _, job, _ = locations(config)
                marker = job / 'quotefactory.stop'
                if marker.parent.is_dir():
                    marker.touch()
            signal_failed = False
            try:
                self._signal(pid, birth)
            except (OSError, subprocess.SubprocessError):
                # Windows 控制台广播也可能使发送工具非零退出。以目标的
                # PID 与创建时间核验结果为准，允许服务完成自己的清理。
                signal_failed = True
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            with self.lock:
                if self._live(unit) is False:
                    self.units[name] = Unit()
                    self._save()
                    return True
            self.stop_event.wait(.2)
        with self.lock:
            if self._live(unit) is False:
                self.units[name] = Unit()
                self._save()
                return True
            unit.state = 'stop_timeout'
            unit.reason = '停止信号未确认，进程仍在运行' if signal_failed else '等待进程退出超时'
        return False

    @staticmethod
    def _signal(pid, birth):
        if process_identity(pid) != birth:
            return
        if os.name == 'nt':
            python = str(Path(sys.executable).with_name('python.exe'))
            command = [python, '-B', str(ROOT / 'scripts/guanheng_manager.py'), 'signal', str(pid), birth]
            subprocess.run(command, creationflags=subprocess.CREATE_NO_WINDOW, timeout=5, check=True)
        else:
            try:
                os.killpg(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
