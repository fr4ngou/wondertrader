"""Web + Tray runtime shell replacing the legacy single-instance Tkinter window."""
from __future__ import annotations

from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import threading
import urllib.request

from .autostart import refresh_manager_icon
from .runtime import _lease, _load, _save
from .setup import ROOT, working_root
from .service import ManagerController, ManagerHttpServer
from .tray import ManagerWindow, SystemTray, allow_foreground, confirm_exit


class Manager:
    """Single-instance local web/tray shell for the multi-instance QMT Proxy Manager."""

    def __init__(self, application=None, *, state_root: str | Path | None = None,
                 minimized: bool = False, no_browser: bool = False,
                 no_tray: bool = False, port: int = 0, recovering=False, lifecycle=None):
        self.application = application
        self.state_root = Path(state_root).resolve() if state_root else working_root(ROOT)
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.minimized = bool(minimized)
        self.no_browser = bool(no_browser)
        self.no_tray = bool(no_tray)
        self.port = int(port)
        self.recovering = recovering
        self._lifecycle = lifecycle or (lambda event: None)
        self._stop_event = threading.Event()
        self._lock_ctx = None
        self.controller: ManagerController | None = None
        self.server: ManagerHttpServer | None = None
        self.tray: SystemTray | None = None

    def _server_info_path(self) -> Path:
        key = sha256(os.path.normcase(str(self.state_root)).encode('utf-8')).hexdigest()[:12]
        override = os.environ.get('QMT_MANAGER_RUNTIME_DIR')
        if override:
            base = Path(override)
        elif os.name == 'nt' and os.environ.get('LOCALAPPDATA'):
            base = Path(os.environ['LOCALAPPDATA']) / 'Guanheng' / 'QmtProxyManager'
        else:
            base = self.state_root
        base.mkdir(parents=True, exist_ok=True)
        return base / f'.manager-server-{key}.json'

    def _wake_existing_if_running(self) -> bool:
        try:
            info = _load(self._server_info_path())
            if self.minimized or self.no_browser:
                return True
            allow_foreground(info.get('pid'))
            req = urllib.request.Request(
                info['base_url'] + '/api/system/wake', data=b'{}',
                headers={'Content-Type': 'application/json', 'X-Qmt-Manager-Token': info['token']},
                method='POST',
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                return resp.status == 200 and json.loads(resp.read()).get('opened') is True
        except (OSError, ValueError, KeyError):
            return False

    def start(self) -> bool:
        lease = _lease(self.state_root / '.manager-instance.lock')
        if not lease.__enter__():
            lease.__exit__(None, None, None)
            if self._wake_existing_if_running():
                return False
            raise RuntimeError('已有另一个 QMT Proxy 管理器实例正在启动或持有锁')
        self._lock_ctx = lease

        try:
            refresh_manager_icon()
        except (OSError, ValueError):
            logging.warning('更新登录自启图标失败', exc_info=True)

        self.controller = ManagerController(self.state_root)
        self.server = ManagerHttpServer(self.controller, port=self.port)
        self.server.window = ManagerWindow('QMT Proxy 多实例管理器', self.server.launch_url)
        self.controller.set_shutdown_callback(lambda: self.stop('web'))
        with self.controller.changing():
            self.server.start()
            if not self.recovering:
                self.controller.start_on_boot()
            self.controller.start_guardian()
        info_path = self._server_info_path()
        _save(info_path, {
            'pid': os.getpid(),
            'port': self.server.port,
            'base_url': self.server.base_url,
            'token': self.server.token,
        })
        if os.name != 'nt':
            try:
                os.chmod(info_path, 0o600)
            except OSError:
                pass
        if not self.no_tray:
            self.tray = SystemTray(
                tooltip='QMT Proxy 多实例管理器',
                on_open=self.server.window.open,
                on_quit=self._confirm_tray_exit,
            )
            self.tray.start()
        if not self.minimized and not self.no_browser:
            self.server.window.open()
        return True

    def _confirm_tray_exit(self):
        def shutdown():
            self.controller.stop_managed_proxies()
            self.stop('tray')

        confirm_exit('退出 QMT Proxy 管理器',
                     '确定停止所有受管 Proxy 并退出管理器？\n业务和全推连接将断开。QMT 终端及其中的模型会继续运行。',
                     shutdown)

    def stop(self, reason='requested'):
        self._lifecycle(reason)
        if self.controller and reason in ('web', 'tray'):
            self.controller.exit_notice.set()
        self._stop_event.set()

    def close(self):
        self._stop_event.set()
        if self.tray is not None:
            self.tray.stop()
            self.tray = None
        if self.controller is not None:
            self.controller.close()
            self.controller = None
        if self.server is not None:
            self.server.close()
            self.server = None
        server_info = self._server_info_path()
        if server_info.is_file():
            try:
                server_info.unlink()
            except OSError:
                pass
        if self._lock_ctx is not None:
            self._lock_ctx.__exit__(None, None, None)
            self._lock_ctx = None

    def run(self):
        try:
            if not self.start():
                return
            self._lifecycle('ready')
            while not self._stop_event.wait(0.5):
                if not self.server.is_alive():
                    raise RuntimeError('管理 HTTP 服务线程意外退出')
        except KeyboardInterrupt:
            self.stop('interrupt')
        finally:
            if self._lock_ctx is not None:
                self.close()
