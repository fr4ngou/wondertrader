"""Windows 桌面入口和每个部署独立的用户登录自启。"""

from hashlib import sha256
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from .state import ROOT


def open_window(url):
    from manager.tray import open_app_window
    return open_app_window(url)


def tray(open_panel, open_exit):
    if os.name != 'nt':
        return None
    from manager.tray import SystemTray
    icon = SystemTray(tooltip='观衡服务管理器', on_open=open_panel, on_quit=open_exit,
                      open_label='打开观衡服务管理器', window_class='GuanhengManagerTrayWindow')
    icon.start()
    return icon


def _shortcut(app):
    from manager.autostart import _startup_folder

    deploy = str(app.store.root)
    key = sha256(os.path.normcase(deploy).encode()).hexdigest()[:24]
    link = _startup_folder() / f'GuanhengManager-{key}.lnk'
    target = Path(sys.executable).with_name('pythonw.exe')
    args = subprocess.list2cmdline(['-I', '-B', str(ROOT / 'scripts/guanheng_manager.py'), 'serve',
                                   '--root', deploy, '--minimized'])
    return link, f'Guanheng Manager {key}', str(target), args


def autostart_status(app):
    from manager.autostart import _shell_link

    if os.name != 'nt' or app.mock:
        return {'supported': False, 'enabled': False}
    link, owner, target, args = _shortcut(app)
    enabled = link.is_file() and not link.is_symlink() and _shell_link(link, owner, target, args, 'inspect')
    return {'supported': True, 'enabled': enabled}


def autostart(app, enabled):
    from manager.autostart import _shell_link

    if os.name != 'nt' or app.mock:
        raise ValueError('登录自启需要 Windows 用户会话')
    link, owner, target, args = _shortcut(app)
    if link.is_symlink() or (link.exists() and not _shell_link(link, owner, target, args, 'inspect')):
        raise ValueError('启动目录已有同名程序，请人工核实')
    if enabled:
        with TemporaryDirectory(dir=link.parent) as tmp:
            target_link = Path(tmp) / link.name
            _shell_link(target_link, owner, target, args, 'create')
            os.replace(target_link, link)
    else:
        link.unlink(missing_ok=True)
    return {'supported': True, 'enabled': enabled}
