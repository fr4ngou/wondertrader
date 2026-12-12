"""观衡服务管理器的本机命令入口。"""

import argparse
from pathlib import Path
import os
import signal
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from .connections import adapter_imports
from .guardian import loopback_http
from .state import ROOT, Store, lease, private_root, read, write


def serve(args):
    from .desktop import open_window, tray
    from .http import ManagerServer
    from .service import Manager, token

    root = args.root.resolve()
    if args.mock and root == (ROOT / 'build/guanheng-manager').resolve():
        raise ValueError('mock 须使用独立的 --root')
    root.mkdir(parents=True, exist_ok=True)
    private = private_root(root, args.mock)
    location = private / 'listen.json'
    with lease(private / 'app.lock') as hold:
        if hold is None:
            if args.headless:
                raise RuntimeError('此部署的管理器已在运行')
            target = read(location)
            requested = {}
            if args.web_port is not None:
                requested['web'] = args.web_port
            if args.wt_port is not None:
                requested['wt_monitor'] = args.wt_port
            loopback_http(target['port'], 'POST', '/api/system/wake', token(private, 'wake.token'), requested)
            return 0
        store = Store(root)
        if args.web_port is not None or args.wt_port is not None:
            version, config = store.current()
            if args.web_port is not None:
                config['web_port'] = args.web_port
            if args.wt_port is not None:
                config['wt_monitor_port'] = args.wt_port
                if 'wt_monitor' not in config['autostart_services']:
                    config['autostart_services'].insert(0, 'wt_monitor')
            if config != store.current()[1]:
                store.publish(config, version)
        app = Manager(store, private, args.mock)
        if args.wt_port is not None:
            app.guardian.start('wt_monitor')
        if args.web_port is not None:
            app.guardian.start('web')
        port = args.port if args.port is not None else store.current()[1]['manager_port']
        with ManagerServer(port, app) as server:
            def open_panel():
                open_window(server.open_url())

            def open_exit():
                open_window(server.open_url() + '&exit=1')

            def stop(_sig, _frame):
                def finish():
                    try:
                        result = app.exit('prepare')
                        if result['state'] == 'prepared' and app.exit('continue')['state'] == 'completed':
                            server.shutdown()
                    except (ValueError, OSError, RuntimeError):
                        if not args.headless:
                            open_panel()

                Thread(target=finish, daemon=True).start()

            app.wake = open_panel
            desktop = tray(open_panel, open_exit) if not args.headless else None
            signal.signal(signal.SIGINT, stop)
            signal.signal(signal.SIGTERM, stop)
            write(location, {'port': server.server_port}, private=True)
            app.start()
            try:
                if not args.headless and not args.minimized:
                    open_panel()
                if sys.stdout:
                    print(server.open_url() if args.show_ticket else server.origin, flush=True)
                server.serve_forever(poll_interval=.25)
            finally:
                app.close()
                if desktop:
                    desktop.stop()
                location.unlink(missing_ok=True)
        return 0


def main(argv=None):
    adapter_imports()
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    server = commands.add_parser('serve', help='启动管理器')
    server.add_argument('--root', type=Path, default=ROOT / 'build/guanheng-manager')
    server.add_argument('--port', type=int)
    server.add_argument('--web-port', type=int)
    server.add_argument('--wt-port', type=int)
    server.add_argument('--headless', action='store_true')
    server.add_argument('--minimized', action='store_true')
    server.add_argument('--show-ticket', action='store_true', help='在本机终端打印一次性票据')
    server.add_argument('--mock', action='store_true', help='只运行隔离的模拟服务')
    commands.add_parser('check', help='验证本机配置发布与管理器启动条件')
    for name in ('unit', 'mock-unit', 'signal'):
        worker = commands.add_parser(name, help=argparse.SUPPRESS)
        worker.add_argument('arguments', nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if os.name != 'nt':
        os.umask(0o077)
    try:
        if args.action == 'serve':
            return serve(args)
        if args.action == 'check':
            with TemporaryDirectory() as temporary:
                store = Store(Path(temporary))
                version, _ = store.current()
                if version != 1 or not (store.config / str(version) / 'guanheng.local.json').is_file():
                    raise RuntimeError('配置发布检查失败')
            print('观衡服务管理器本机配置检查通过')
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
        if sys.stderr:
            print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
