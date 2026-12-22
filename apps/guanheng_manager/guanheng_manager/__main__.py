"""观衡启动器的本机命令入口。"""

import argparse
from pathlib import Path
import os
import signal
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Event

from .connections import adapter_imports
from .state import ROOT, Store, lease, private_root


def headless(app):
    """终端模式也只启动 Server，不另开管理监听。"""
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    announced = False
    while not stop.wait(.25):
        if not announced:
            try:
                info = app.status()
                if info['server']['state'] == 'ready':
                    if sys.stdout:
                        print(app.web_url(), flush=True)
                    announced = True
                elif info['server']['state'] == 'unconfigured':
                    raise RuntimeError(info['server']['reason'] or '服务端启动失败')
            except sqlite3.OperationalError:
                continue  # Guardian 自行调度受管进程的重试。
    app.tray_exit()


def serve(args):
    from .configuration import initialize_settings
    from .launcher import Launcher

    root = args.root.resolve()
    if args.mock and root == (ROOT / 'build/guanheng-manager').resolve():
        raise ValueError('mock 须使用独立的 --root')
    native = os.name == 'nt' and not args.headless
    if native:
        from . import win32_launcher

    root.mkdir(parents=True, exist_ok=True)
    private = private_root(root, args.mock)
    with lease(private / 'app.lock') as hold:
        if hold is None:
            if native:
                win32_launcher.wake(private)
                return 0
            raise RuntimeError('此部署的启动器已在运行')
        store = Store(root)
        if args.web_port is not None:
            initialize_settings(store)
            version, config = store.current()
            if config['web_port'] != args.web_port:
                store.publish(config | {'web_port': args.web_port}, version)
        app = Launcher(store, private, args.mock)
        if native:
            win32_launcher.run(app, args.minimized)
        else:
            app.start()
            try:
                headless(app)
            finally:
                app.close()
    return 0


def set_login(args):
    from getpass import GetPassWarning, getpass
    from warnings import catch_warnings, simplefilter
    from .user_auth import set_account

    root = args.root.resolve()
    if args.mock and root == (ROOT / 'build/guanheng-manager').resolve():
        raise ValueError('mock 须使用独立的 --root')
    private = private_root(root, args.mock)
    with lease(private / 'server.lock') as hold:
        if hold is None:
            raise RuntimeError('请先停止 Guanheng Server，再在本机设置登录凭据')
        with catch_warnings():
            simplefilter('error', GetPassWarning)
            try:
                password = getpass('观衡新密码（至少 15 个字符） ')
                confirmation = getpass('再次输入观衡新密码 ')
            except (GetPassWarning, EOFError, KeyboardInterrupt):
                raise ValueError('需要能隐藏输入的交互式终端') from None
        if password != confirmation:
            raise ValueError('两次输入的密码不同')
        set_account(private / 'operator.json', args.username, password)
    print('观衡登录凭据已保存')
    return 0


def main(argv=None):
    adapter_imports()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    server = commands.add_parser('serve', help='启动观衡启动器')
    server.add_argument('--root', type=Path, default=ROOT / 'build/guanheng-manager')
    server.add_argument('--web-port', type=int)
    backend = commands.add_parser('server', help='启动 Guanheng Server')
    backend.add_argument('--root', type=Path, required=True)
    backend.add_argument('--config-version', type=int, help=argparse.SUPPRESS)
    backend.add_argument('--mock', action='store_true')
    server.add_argument('--headless', action='store_true')
    server.add_argument('--minimized', action='store_true')
    login = commands.add_parser('set-login', help='在服务器本机设置或重置观衡登录凭据')
    login.add_argument('--root', type=Path, default=ROOT / 'build/guanheng-manager')
    login.add_argument('--username', required=True)
    login.add_argument('--mock', action='store_true')
    server.add_argument('--mock', action='store_true', help='只运行隔离的模拟服务')
    commands.add_parser('initialize', help='补齐基础服务配置')
    commands.add_parser('check', help='验证本机配置发布与管理器启动条件')
    for name in ('unit', 'mock-unit', 'signal'):
        worker = commands.add_parser(name, help=argparse.SUPPRESS)
        worker.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    # 受管进程的输出重定向到日志文件。Windows 的默认编码随系统区域变化，
    # 且 server 使用 -I 启动，不读取 PYTHONIOENCODING。
    if os.name == 'nt' and args.action in ('server', 'unit', 'mock-unit'):
        for stream in (sys.stdout, sys.stderr):
            if stream is not None and not stream.isatty():
                stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    if os.name != 'nt':
        os.umask(0o077)
    try:
        if args.action == 'serve':
            return serve(args)
        if args.action == 'set-login':
            return set_login(args)
        if args.action == 'server':
            from .server import run
            return run(args.root.resolve(), args.mock, args.config_version)
        if args.action == 'initialize':
            from .initialize import initialize
            initialize((ROOT / 'build/guanheng-manager').resolve())
            return 0
        if args.action == 'check':
            with TemporaryDirectory() as temporary:
                store = Store(Path(temporary))
                version, _ = store.current()
                if version != 1 or not (store.config / str(version) / 'guanheng.local.json').is_file():
                    raise RuntimeError('配置发布检查失败')
            print('观衡启动器本机配置检查通过')
            return 0
        if args.action == 'signal':
            from .units import windows_signal
            return windows_signal(*args.arguments)
        if args.action == 'unit':
            from .units import run
        else:
            from .mock import run
        return run(args.arguments)
    except (OSError, ValueError, RuntimeError) as exc:
        if args.action == 'serve' and os.name == 'nt' and not args.headless:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, str(exc), '观衡启动器', 0x10)
        elif sys.stderr:
            print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
