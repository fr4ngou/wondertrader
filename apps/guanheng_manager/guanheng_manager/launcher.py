"""本机托盘启动器。只识别 Guanheng Server，业务管理由 Server 提供。"""

import os
from pathlib import Path
import sys
from threading import Event, RLock

from .configuration import initialize_settings
from .guardian import Guardian, loopback_http
from .http import log_tail
from .preflight import Conflict
from .service import token
from .state import ROOT, read


class Launcher:
    def __init__(self, store, private, mock):
        self.store, self.private, self.mock = store, private, mock
        self.closing = Event()
        self.mutation = RLock()
        self.wake_token = token(private, 'wake.token')
        self.web_token = token(private, 'manager-to-web.token')
        self.manager_token = token(private, 'web-to-manager.token')
        self.guardian = Guardian(store.root, private, self.spec, self.probe, ('web',),
                                 services=('web',), registry='server-process.json')
        self.guardian.start('web')

    def spec(self, _):
        version = initialize_settings(self.store)
        config = self.store.current()[1]
        python = sys.executable if self.mock else config['web_python']
        if self.mock and os.name == 'nt':
            python = str(Path(python).with_name('python.exe'))
        if not Path(python).is_file():
            return 'unconfigured', '请先执行 scripts/setup.cmd'
        command = [python, '-I', '-B', str(ROOT / 'scripts/guanheng_manager.py'), 'server',
                   '--root', str(self.store.root), '--config-version', str(version)]
        if self.mock:
            command.append('--mock')
        return version, command, self.store.root, dict(os.environ, TZ='CST-8' if os.name == 'nt' else 'Asia/Shanghai')

    def running_port(self, version):
        with self.store.connect() as db:
            row = db.execute("SELECT json_extract(CAST(body AS TEXT), '$.web_port') FROM versions WHERE version=?",
                             (version,)).fetchone()
        return row[0]

    def probe(self, _, version, pid):
        record = read(self.private / 'server-ready.json')
        port = record.get('port')
        user_port = self.running_port(version)
        if (record.get('version') != version or record.get('user_port') != user_port
                or pid not in (record.get('pid'), record.get('launcher'))
                or type(port) is not int or not 1 <= port <= 65535 or port == user_port):
            return 'unknown', '没有找到本次启动的进程通道'
        info = loopback_http(port, 'GET', '/internal/server-ready', self.web_token, timeout=1)
        if any(info.get(name) != record.get(name) for name in ('version', 'pid', 'launcher', 'user_port')):
            return 'unknown', '端口上的进程与本次启动不符'
        return 'ready', ''

    def start(self):
        self.guardian.thread.start()

    def close(self):
        self.guardian.stop_event.set()
        self.guardian.thread.join(timeout=8)

    def tray_exit(self):
        with self.mutation:
            if not self.guardian.stop('web'):
                raise Conflict('等待 Guanheng Server 停止超时，请检查启动日志')
            self.closing.set()

    def status(self):
        with self.mutation:
            version, config = self.store.current()
            unit = self.guardian.snapshot()['web']
            return dict(server=unit, version=version, port=config['web_port'],
                        active_port=self.running_port(unit['config_version']) if unit['pid'] else None)

    def log(self):
        unit = self.guardian.snapshot()['web']
        return f"Server PID: {unit['pid'] or '—'}\n" + (log_tail(self, 'web') or '暂无日志')

    def start_server(self):
        with self.mutation:
            if not self.closing.is_set() and not self.guardian.snapshot()['web']['pid']:
                initialize_settings(self.store)
                self.guardian.start('web')

    def stop_server(self):
        with self.mutation:
            if not self.guardian.stop('web'):
                raise Conflict('等待服务端停止超时，请核对日志')

    def save_port(self, port, version):
        with self.mutation:
            unit = self.guardian.snapshot()['web']
            if unit['pid'] or (unit['desired'] and unit['state'] != 'circuit_open'):
                raise Conflict('请先停止服务端再改端口')
            if unit['desired']:
                self.stop_server()
            config = self.store.current()[1]
            return self.store.publish(config | {'web_port': port}, version)

    def web_url(self):
        with self.mutation:
            unit = self.guardian.snapshot()['web']
            if self.closing.is_set() or unit['state'] != 'ready':
                raise Conflict('服务端尚未就绪')
            return f"http://127.0.0.1:{self.running_port(unit['config_version'])}/"
