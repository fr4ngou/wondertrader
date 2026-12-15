"""在登录 QMT 的 Windows 账户启动本机 Web/托盘管理器。"""
import argparse
from collections import deque
import multiprocessing
import os
from pathlib import Path
import sys
import threading
import time
import traceback


def enable_windows_dpi():
    """在 Windows 下声明系统 DPI 感知。"""
    if sys.platform != 'win32':
        return
    import ctypes
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    try:
        set_context = user32.SetProcessDpiAwarenessContext
    except AttributeError:
        user32.SetProcessDPIAware()
    else:
        set_context.argtypes = [ctypes.c_void_p]
        set_context(ctypes.c_void_p(-2))


def _report_startup_error(state_root: Path, exc: Exception):
    log_path = state_root / 'manager-startup-error.log'
    try:
        state_root.mkdir(parents=True, exist_ok=True)
        with open(log_path, 'a', encoding='utf-8') as stream:
            stream.write(traceback.format_exc() + '\n')
    except OSError:
        pass
    msg = f'QMT Proxy 管理器启动失败，请确认程序目录可写且配置库未损坏。\n\n{exc}\n\n错误日志：{log_path}'
    if sys.platform == 'win32':
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, 'QMT Proxy 管理器启动失败', 0x10)
            return
        except Exception:
            pass
    sys.stderr.write(msg + '\n')


def _record(root, message):
    # 只记生命周期，不把启动票据、请求参数和凭据写入日志。
    try:
        with (root / 'manager-lifecycle.log').open('a', encoding='utf-8') as stream:
            stamp = time.strftime('%Y-%m-%d %H:%M:%S')
            stream.write(f'{stamp} pid={os.getpid()} {message}\n')
    except OSError:
        pass


_STARTING, _READY, _STOPPING = range(3)


def _serve(args, root, phase, recovering):
    enable_windows_dpi()
    lock = threading.Lock()

    def lifecycle(event):
        with lock:
            if phase.value == _STOPPING:
                return
            phase.value = _READY if event == 'ready' else _STOPPING
            _record(root, f'ready port={manager.server.port} supervisor={os.getppid()} recovery={recovering}'
                    if event == 'ready' else f'exit_requested source={event}')

    adapter = Path(__file__).resolve().parent
    connector = adapter.parents[1] / 'connectors/qmt_shm'
    sys.path[:0] = [str(adapter), str(connector / 'agent'), str(connector / 'host')]
    try:
        from manager.desktop import Manager
        manager = Manager(
            state_root=root,
            recovering=recovering,
            lifecycle=lifecycle,
            minimized=args.minimized,
            no_browser=args.no_browser,
            no_tray=args.no_tray,
            port=args.port,
        )
        manager.run()
    except Exception as exc:
        if phase.value == _STARTING:
            _report_startup_error(root, exc)
        else:
            frames = traceback.extract_tb(exc.__traceback__)
            location = ' > '.join(f'{Path(f.filename).name}:{f.lineno}:{f.name}' for f in frames)
            _record(root, f'worker_error type={type(exc).__name__} at={location}')
        sys.exit(1)


def _supervise(args, root):
    # 仅监视自己拉起的进程句柄，既不按进程名查杀，也不把网络超时当作进程退出。
    context = multiprocessing.get_context('spawn')
    failures = deque()
    recovering = False
    while True:
        phase = context.RawValue('b', _STARTING)
        worker = context.Process(target=_serve, args=(args, root, phase, recovering))
        worker.start()
        worker.join()
        code = worker.exitcode
        pid = worker.pid
        worker.close()
        if phase.value != _READY:
            # 唤醒已有窗口、初始化失败、用户主动退出都不应重新启动。
            if phase.value == _STOPPING or code:
                _record(root, f'exited worker={pid} code={code} phase={phase.value}')
            return code
        now = time.monotonic()
        while failures and now - failures[0] >= 60:
            failures.popleft()
        if len(failures) >= 3:
            _record(root, f'recovery_limit worker={pid} code={code}')
            return 1
        delay = 2 ** len(failures)
        _record(root, f'unexpected_exit worker={pid} code={code} retry_in={delay}s')
        failures.append(now)
        time.sleep(delay)
        recovering = True


def main(argv=None):
    cli = argparse.ArgumentParser(description='QMT Proxy 多实例管理器')
    cli.add_argument('--minimized', action='store_true', help='仅驻留系统托盘并执行随管理器启动，不弹出主窗口')
    cli.add_argument('--no-browser', action='store_true', help='不自动拉起浏览器应用窗口')
    cli.add_argument('--no-tray', action='store_true', help='不注册系统托盘图标')
    cli.add_argument('--port', type=int, default=0, help='本机管理 HTTP 服务端口（默认自动分配）')
    args = cli.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from manager.setup import ROOT, working_root
    root = working_root(ROOT)
    try:
        root.mkdir(parents=True, exist_ok=True)
        return _supervise(args, root)
    except Exception as exc:
        _report_startup_error(root, exc)
        return 1


if __name__ == '__main__':
    sys.exit(main())
