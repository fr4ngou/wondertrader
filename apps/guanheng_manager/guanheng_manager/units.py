"""按受管配置启动服务；管理器不直接启动在线策略。"""

from pathlib import Path
import os
import signal
import subprocess
import sys
from threading import Lock, Thread

from .state import ROOT, read, write


def run(argv):
    name, raw_root, raw_folder, port, static, strategies, observation_config = argv
    folder = Path(raw_folder)
    if os.name == 'nt' and name != 'collection':
        signal.signal(signal.SIGBREAK, lambda _sig, _frame: signal.raise_signal(signal.SIGINT))
    if name == 'web':
        from guanheng_app.__main__ import main
        sys.argv[1:] = ['--config', str(folder / 'guanheng.local.json'), '--host', '127.0.0.1', '--port', port]
        if Path(static).is_dir():
            sys.argv.extend(['--static-directory', static])
        return main()
    if name == 'wt_monitor':
        from .connections import adapter_imports
        adapter_imports()
        from native_runtime import check_wheel
        check_wheel('WtMsgQue')
        from wtpy.monitor import WtMonSvr
        return WtMonSvr(deploy_dir=strategies).run(host='127.0.0.1', port=int(port))
    if name == 'observation':
        from guanheng_app.observation.simple_config import load_config
        from guanheng_app.observation.worker import main
        source = load_config(Path(observation_config))
        if source.data_root.resolve() != Path(raw_root) / 'observations':
            raise ValueError('观察任务与观衡 Web 必须使用同一个 observations 目录')
        if os.name == 'nt':
            # Windows venv 启动器留在前台等待真正的 Python 进程退出。
            from guanheng_app.process_evidence import bind_worker_lifetime
            from .guardian import process_identity
            bind_worker_lifetime()
            parent, worker = os.getppid(), os.getpid()
            write(Path(raw_root) / 'cache/observation-worker.json', {
                'launcher': parent, 'launcher_birth': process_identity(parent),
                'worker': worker, 'worker_birth': process_identity(worker),
            })
        return main(['--config', observation_config, '--daemon'], managed=True)
    if name == 'collection':
        from .collection import run as collection
        return collection(read(folder / 'collection.json'))
    raise ValueError('未知服务')


_catalog = Lock()


def refresh_catalog(store, config):
    if not _catalog.acquire(blocking=False):
        raise RuntimeError('证券目录正在刷新')
    root = store.root

    def refresh():
        try:
            with (root / 'logs/observation.log').open('ab') as log:
                subprocess.run(
                    [config['web_python'], '-B', str(ROOT / 'scripts/build_security_catalog.py'),
                     '--output', str(root / 'cache/security-catalog.json')],
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    timeout=600, check=False,
                    **({'creationflags': subprocess.CREATE_NO_WINDOW} if os.name == 'nt' else {}),
                )
        finally:
            _catalog.release()

    Thread(target=refresh, daemon=True).start()


def windows_signal(pid, birth):
    import ctypes
    from ctypes import wintypes as w

    from .guardian import process_identity

    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.FreeConsole()
    target = int(pid)
    if process_identity(target, expected_created=birth) != birth:
        return
    if not kernel.AttachConsole(target):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        handler = ctypes.WINFUNCTYPE(w.BOOL, w.DWORD)
        kernel.SetConsoleCtrlHandler.argtypes = [handler, w.BOOL]
        ignore_break = handler(lambda event: event == 1)
        if not kernel.SetConsoleCtrlHandler(ignore_break, True):
            raise ctypes.WinError(ctypes.get_last_error())
        if process_identity(target, expected_created=birth) != birth:
            return
        if not kernel.GenerateConsoleCtrlEvent(1, 0):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.FreeConsole()
