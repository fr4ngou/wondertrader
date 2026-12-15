"""当前交互用户的 Startup 快捷方式；目标与参数分存，支持长安装路径。"""
import ctypes
from ctypes import wintypes as w
from functools import lru_cache
import hashlib
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from .runtime import ENTRY, _control_root, _lease, _load, _regular, _save

ICON_FILE = Path(__file__).resolve().parent / 'web' / 'favicon.ico'


def _startup_folder():
    folder = ctypes.create_unicode_buffer(260)
    lookup = ctypes.WinDLL('shell32').SHGetFolderPathW
    lookup.argtypes = [w.HWND, ctypes.c_int, w.HANDLE, w.DWORD, w.LPWSTR]
    lookup.restype = ctypes.c_long
    if lookup(None, 7, None, 0, folder) < 0:  # CSIDL_STARTUP 由 Shell 按当前用户及重定向配置解析。
        raise OSError('无法定位当前用户的 Windows 启动目录')
    return Path(folder.value)


def _spec(pair, public_dir):
    key = hashlib.sha256(os.path.normcase(str(pair)).encode()).hexdigest()
    link = _startup_folder() / ('QmtProxy-' + key + '.lnk')
    target = str(Path(sys.executable).with_name('pythonw.exe'))
    args = subprocess.list2cmdline(['-I', '-B', str(ENTRY), 'start-managed', '--pair', str(pair),
                                  '--public-status-dir', str(public_dir)])
    return link, 'QMT Proxy ' + key, target, args


def _shell_link(link, owner, target, args, action):
    # 固定脚本不拼接路径。状态轮询按文件摘要复用上次的 COM 检查结果。
    program = r"""
$ErrorActionPreference = 'Stop'
$link = (New-Object -ComObject WScript.Shell).CreateShortcut($env:QPM_LINK)
if ($env:QPM_ACTION -eq 'create') {
    $link.TargetPath = $env:QPM_TARGET
    $link.Arguments = $env:QPM_ARGS
    $link.WorkingDirectory = [IO.Path]::GetDirectoryName($env:QPM_TARGET)
    $link.Description = $env:QPM_OWNER
    if ($env:QPM_ICON) {
        $link.IconLocation = $env:QPM_ICON
    }
    $link.Save()
} elseif (($link.Description -cne $env:QPM_OWNER) -or ($link.TargetPath -ine $env:QPM_TARGET) -or
          ($link.Arguments -cne $env:QPM_ARGS)) {
    exit 2
} elseif ($env:QPM_ACTION -eq 'refresh-icon' -and $env:QPM_ICON -and
          (($link.IconLocation -replace ',\s*0$', ',0') -ine $env:QPM_ICON)) {
    $link.IconLocation = $env:QPM_ICON
    $link.Save()
}
"""
    powershell = Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'
    icon_loc = str(ICON_FILE) + ',0' if ICON_FILE.is_file() else ''
    env = dict(os.environ, QPM_LINK=str(link), QPM_OWNER=owner, QPM_TARGET=target, QPM_ARGS=args, QPM_ACTION=action, QPM_ICON=icon_loc)
    try:
        result = subprocess.run([str(powershell), '-NoProfile', '-NonInteractive', '-STA', '-Command', program],
                                env=env, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW,
                                timeout=5 if action == 'refresh-icon' else None)
    except subprocess.TimeoutExpired as exc:
        raise OSError('更新 Windows 快捷方式图标超时') from exc
    if result.returncode == 2 and action in ('inspect', 'refresh-icon'):
        return False
    if result.returncode:
        raise OSError('Windows 快捷方式操作失败')
    return True


@lru_cache(maxsize=64)
def _matches(link, owner, target, args, link_digest):
    # Shell 可能仅更新 .lnk 的跟踪元数据。每份新内容只解析一次，不阻塞每次界面刷新。
    return _shell_link(link, owner, target, args, 'inspect')


def _signature(target, args):
    return hashlib.sha256((os.path.normcase(target) + '\0' + args).encode()).hexdigest()


def enabled(pair, public_dir):
    if os.name != 'nt':
        return False
    link, owner, target, args = _spec(pair, public_dir)
    if not link.exists():
        return False
    _regular(link)
    receipt = _load(pair/'.manager'/'autostart.json')
    digest = hashlib.sha256(link.read_bytes()).hexdigest()
    if receipt.get('command') == _signature(target, args) and receipt.get('link') == digest:
        return True
    return _matches(link, owner, target, args, digest)


def configure(pair, public_dir, enable):
    if os.name != 'nt':
        raise OSError('登录自启需要 Windows 用户会话')
    root = _control_root(pair)
    link, owner, target, args = _spec(pair, public_dir)
    with _lease(root/'autostart.lock') as acquired:
        if not acquired:
            raise RuntimeError('本实例正在修改登录自启设置')
        _regular(link)
        receipt = root/'autostart.json'
        if link.exists():
            previous = _load(receipt)
            digest = hashlib.sha256(link.read_bytes()).hexdigest()
            if not (_matches(link, owner, target, args, digest)
                    or previous.get('target') and _matches(link, owner, previous['target'], previous['arguments'], digest)):
                raise ValueError('启动目录中的同名快捷方式指向其他程序，已保留原文件')
        if enable:
            from proxy.manifest import verify_manifest
            verify_manifest(pair)
            with TemporaryDirectory(dir=link.parent) as tmp:
                stage = Path(tmp)/link.name
                _shell_link(stage, owner, target, args, 'create')
                signature = hashlib.sha256(stage.read_bytes()).hexdigest()
                os.replace(stage, link)
            _save(receipt, dict(command=_signature(target, args), link=signature, target=target, arguments=args))
        else:
            link.unlink(missing_ok=True)
            _regular(receipt)
            receipt.unlink(missing_ok=True)


def _manager_spec(folder=None):
    base = _startup_folder() if folder is None else Path(folder)
    manager_entry = ENTRY.with_name('qmt_manager.py')
    link = base / 'QmtProxyManager.lnk'
    target = str(Path(sys.executable).with_name('pythonw.exe'))
    args = subprocess.list2cmdline(['-I', '-B', str(manager_entry), '--minimized'])
    return link, 'QMT Proxy Manager', target, args


def manager_enabled(folder=None):
    if os.name != 'nt':
        return False
    link, owner, target, args = _manager_spec(folder)
    if not link.exists():
        return False
    _regular(link)
    digest = hashlib.sha256(link.read_bytes()).hexdigest()
    return _matches(link, owner, target, args, digest)


def refresh_manager_icon(folder=None):
    """启动时更新属于当前安装目录的既有快捷方式图标。"""
    if os.name != 'nt' or not ICON_FILE.is_file():
        return
    link, owner, target, args = _manager_spec(folder)
    if link.exists():
        _regular(link)
        _shell_link(link, owner, target, args, 'refresh-icon')


def configure_manager(enable, folder=None):
    if os.name != 'nt':
        raise OSError('登录自启需要 Windows 用户会话')
    link, owner, target, args = _manager_spec(folder)
    link.parent.mkdir(parents=True, exist_ok=True)
    _regular(link)
    if enable:
        with TemporaryDirectory(dir=link.parent) as tmp:
            stage = Path(tmp) / link.name
            _shell_link(stage, owner, target, args, 'create')
            os.replace(stage, link)
    else:
        link.unlink(missing_ok=True)
