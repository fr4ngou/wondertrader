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
from .tray import SystemTray, open_app_window


class Manager:
    """Single-instance local web/tray shell for the multi-instance QMT Proxy Manager."""

    def __init__(self, application=None, *, state_root: str | Path | None = None,
                 minimized: bool = False, no_browser: bool = False,
                 no_tray: bool = False, port: int = 0):
        self.application = application
        self.state_root = Path(state_root).resolve() if state_root else working_root(ROOT)
        self.state_root.mkdir(parents=True, exist_ok=True)
        self.minimized = bool(minimized)
        self.no_browser = bool(no_browser)
        self.no_tray = bool(no_tray)
        self.port = int(port)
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

    def _request_wake_url(self) -> str | None:
        info = _load(self._server_info_path())
        base_url = info.get('base_url')
        token = info.get('token')
        if not base_url or not token:
            return None
        req = urllib.request.Request(
            base_url + '/api/system/ticket',
            data=b'{}',
            headers={
                'Content-Type': 'application/json',
                'X-Qmt-Manager-Token': token,
            },
            method='POST',
        )
        with urllib.request.urlopen(req, timeout=2.0) as resp:
            if resp.status != 200:
                return None
            payload = json.loads(resp.read().decode('utf-8'))
            return payload.get('launch_url')

    def _wake_existing_if_running(self) -> bool:
        try:
            launch_url = self._request_wake_url()
            if not launch_url:
                return False
            if not self.minimized and not self.no_browser:
                open_app_window(launch_url)
            return True
        except Exception:
            return False

    def start(self) -> bool:
        self._lock_ctx = _lease(self.state_root / '.manager-instance.lock')
        acquired = self._lock_ctx.__enter__()
        if not acquired:
            self._lock_ctx.__exit__(None, None, None)
            self._lock_ctx = None
            if self._wake_existing_if_running():
                return False
            raise RuntimeError('已有另一个 QMT Proxy 管理器实例正在启动或持有锁')

        try:
            refresh_manager_icon()
        except (OSError, ValueError):
            logging.warning('更新登录自启图标失败', exc_info=True)

        self.controller = ManagerController(self.state_root)
        self.server = ManagerHttpServer(self.controller, port=self.port)
        self.controller.set_shutdown_callback(self.stop)
        self.server.start()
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
        self.controller.start_on_boot()
        self.controller.start_guardian()
        if not self.no_tray:
            self.tray = SystemTray(
                tooltip='QMT Proxy 多实例管理器',
                on_open=lambda: open_app_window(self.server.launch_url()),
                on_quit=self.stop,
            )
            self.tray.start()
        if not self.minimized and not self.no_browser:
            open_app_window(self.server.launch_url())
        return True

    def stop(self):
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
        started = self.start()
        if not started:
            return
        try:
            while not self._stop_event.wait(0.5):
                pass
        except KeyboardInterrupt:
            pass
        finally:
            self.close()
