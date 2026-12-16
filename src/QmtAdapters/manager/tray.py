"""Windows system tray integration and Edge --app launcher without external dependencies."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import threading
import time
import webbrowser


ICON_PATH = Path(__file__).resolve().parent / 'web' / 'favicon.ico'


def find_edge_binary() -> Path | None:
    if os.name != 'nt':
        return None
    for name in ('msedge.exe', 'msedge'):
        found = shutil.which(name)
        if found:
            return Path(found)
    candidates = [
        Path(os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')) / 'Microsoft/Edge/Application/msedge.exe',
        Path(os.environ.get('ProgramFiles', r'C:\Program Files')) / 'Microsoft/Edge/Application/msedge.exe',
        Path(os.environ.get('LocalAppData', '')) / 'Microsoft/Edge/Application/msedge.exe',
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def open_app_window(url: str) -> bool:
    """Open the manager UI in an Edge --app chromeless window when available, falling back to browser."""
    edge = find_edge_binary()
    if edge is not None:
        try:
            subprocess.Popen([str(edge), f'--app={url}', '--window-size=1280,820'], close_fds=True)
            return True
        except OSError:
            logging.exception('Failed to launch Edge --app window; falling back to default browser')
    try:
        return bool(webbrowser.open(url))
    except Exception:
        logging.exception('Failed to open default browser')
        return False


def allow_foreground(pid):
    """从用户刚刚启动的进程，将前台激活权限交给已在运行的管理器。"""
    if os.name == 'nt' and type(pid) is int and 0 < pid < 0xffffffff:
        import ctypes
        ctypes.windll.user32.AllowSetForegroundWindow(ctypes.c_ulong(pid))


class _Windows:
    """Edge 常把 --app 转给已有浏览器进程，启动器 PID 不能用来判断窗口是否还在。"""

    def __init__(self):
        import ctypes
        from ctypes import wintypes as wt

        self.user = u = ctypes.WinDLL('user32', use_last_error=True)
        self.callback = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        u.EnumWindows.argtypes = [self.callback, wt.LPARAM]
        u.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        u.IsWindowVisible.argtypes = [wt.HWND]
        u.IsIconic.argtypes = [wt.HWND]
        u.ShowWindowAsync.argtypes = [wt.HWND, ctypes.c_int]
        u.SetForegroundWindow.argtypes = [wt.HWND]

    def find(self, title):
        import ctypes

        found = None
        text = ctypes.create_unicode_buffer(512)
        u = self.user

        @self.callback
        def visit(hwnd, _):
            nonlocal found
            if not u.IsWindowVisible(hwnd) or not u.GetWindowTextW(hwnd, text, len(text)):
                return True
            # Edge 应用窗口有时会附加浏览器名称。隐藏的托盘窗口不能算控制台。
            if text.value != title and not text.value.startswith(title + ' - '):
                return True
            if not u.GetClassNameW(hwnd, text, len(text)) or text.value != 'Chrome_WidgetWin_1':
                return True
            found = hwnd
            return False

        if not u.EnumWindows(visit, 0) and found is None:
            raise ctypes.WinError(ctypes.get_last_error())
        return found

    def activate(self, hwnd):
        if self.user.IsIconic(hwnd):
            self.user.ShowWindowAsync(hwnd, 9)  # SW_RESTORE
        # 前台切换受系统限制。即使只闪烁任务栏，也不能重复创建窗口。
        self.user.SetForegroundWindow(hwnd)


class ManagerWindow:
    """每个后台独占一个控制台。脚本唤醒、托盘和首次打开都走这里。"""

    def __init__(self, title, launch_url):
        # 同一端口重启时，不能激活仍显示旧会话的窗口。标识不包含登录票据。
        self.title = f'{title} · {secrets.token_hex(4)}'
        self.launch_url = launch_url
        self._windows = _Windows() if os.name == 'nt' and find_edge_binary() else None
        self._lock = threading.Lock()
        self._opening = None

    def index(self, page):
        if not self._windows:
            return page
        start = page.index(b'<title>') + len(b'<title>')
        return page[:start] + self.title.encode() + page[page.index(b'</title>', start):]

    def open(self):
        if not self._windows:
            return open_app_window(self.launch_url())
        with self._lock:
            hwnd = self._windows.find(self.title)
            if hwnd:
                self._opening = None
                self._windows.activate(hwnd)
                return True
            if self._opening is not None:
                return True
            if not open_app_window(self.launch_url()):
                return False
            # Edge 启动到首屏出现之间可能有多次打开请求。窗口一出现即解除合并，
            # 不用固定时间防抖，否则用户关闭后立即重开会被误吞。
            self._opening = threading.Thread(target=self._wait_for_window, daemon=True, name='manager-window')
            self._opening.start()
            return True

    def _wait_for_window(self):
        deadline = time.monotonic() + 15
        try:
            while time.monotonic() < deadline:
                with self._lock:
                    if self._opening is not threading.current_thread() or self._windows.find(self.title):
                        return
                time.sleep(.05)
        finally:
            with self._lock:
                if self._opening is threading.current_thread():
                    self._opening = None


def confirm_exit(title, detail, stop_services):
    """确认之前不改变服务状态。停止未完成时保留托盘供重试。"""
    import ctypes
    message = ctypes.windll.user32.MessageBoxW
    if message(None, detail, title, 0x10121) != 1:  # OK / Cancel, default Cancel, foreground
        return
    try:
        stop_services()
    except Exception as exc:
        message(None, f'管理器尚未退出。\n{exc}', title, 0x10030)


class SystemTray:
    """Native Win32 Shell_NotifyIconW tray on Windows; no-op stub on POSIX hosts."""

    def __init__(self, *, tooltip: str = 'QMT Proxy Manager', on_open=None, on_quit=None,
                 open_label: str = '打开 QMT Proxy 控制台', window_class: str = 'QmtProxyManagerTrayWindow'):
        self.tooltip = tooltip
        self.on_open = on_open
        self.on_quit = on_quit
        self.open_label = open_label
        self.window_class = window_class
        self._thread: threading.Thread | None = None
        self._exit_thread = None
        self._hwnd = None
        self._stop_event = threading.Event()

    def start(self):
        if os.name != 'nt' or (self._thread and self._thread.is_alive()):
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_win32, name='qmt-manager-tray', daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if os.name == 'nt' and self._hwnd:
            try:
                import ctypes
                ctypes.windll.user32.PostMessageW(self._hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)
        self._thread = None

    def _run_win32(self):
        import ctypes
        from ctypes import wintypes

        WM_DESTROY = 0x0002
        WM_COMMAND = 0x0111
        WM_LBUTTONDBLCLK = 0x0203
        WM_RBUTTONUP = 0x0205
        WM_USER = 0x0400
        WM_TRAY = WM_USER + 20
        NIF_MESSAGE = 0x00000001
        NIF_ICON = 0x00000002
        NIF_TIP = 0x00000004
        NIM_ADD = 0x00000000
        NIM_DELETE = 0x00000002
        TPM_BOTTOMALIGN = 0x0020
        TPM_LEFTALIGN = 0x0000
        IDI_APPLICATION = 32512
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        SM_CXSMICON = 49
        SM_CYSMICON = 50
        ID_OPEN = 1001
        ID_QUIT = 1002

        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32
        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE
        hinstance = kernel32.GetModuleHandleW(None)
        # Win64 的句柄、WPARAM、LPARAM、LRESULT 均为指针宽度。
        message_args = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user32.DefWindowProcW.argtypes = message_args
        user32.DefWindowProcW.restype = wintypes.LPARAM
        user32.PostMessageW.argtypes = message_args
        user32.PostMessageW.restype = wintypes.BOOL
        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.CreatePopupMenu.argtypes = []
        user32.CreatePopupMenu.restype = wintypes.HMENU
        user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
        user32.TrackPopupMenu.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                          ctypes.c_int, wintypes.HWND, ctypes.c_void_p]
        user32.DestroyMenu.argtypes = [wintypes.HMENU]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        user32.LoadIconW.restype = wintypes.HICON
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        user32.DispatchMessageW.restype = wintypes.LPARAM
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.LoadImageW.restype = wintypes.HICON
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL

        WNDPROC = ctypes.WINFUNCTYPE(wintypes.LPARAM, *message_args)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ('style', wintypes.UINT),
                ('lpfnWndProc', WNDPROC),
                ('cbClsExtra', ctypes.c_int),
                ('cbWndExtra', ctypes.c_int),
                ('hInstance', wintypes.HINSTANCE),
                ('hIcon', wintypes.HICON),
                ('hCursor', wintypes.HANDLE),
                ('hbrBackground', wintypes.HBRUSH),
                ('lpszMenuName', wintypes.LPCWSTR),
                ('lpszClassName', wintypes.LPCWSTR),
            ]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ('cbSize', wintypes.DWORD),
                ('hWnd', wintypes.HWND),
                ('uID', wintypes.UINT),
                ('uFlags', wintypes.UINT),
                ('uCallbackMessage', wintypes.UINT),
                ('hIcon', wintypes.HICON),
                ('szTip', wintypes.WCHAR * 128),
            ]

        class POINT(ctypes.Structure):
            _fields_ = [('x', ctypes.c_long), ('y', ctypes.c_long)]

        tray_ref = self

        @WNDPROC
        def wndproc(hwnd, msg, wparam, lparam):
            if msg == WM_TRAY:
                if lparam == WM_LBUTTONDBLCLK and tray_ref.on_open:
                    user32.SetForegroundWindow(hwnd)
                    tray_ref.on_open()
                elif lparam == WM_RBUTTONUP:
                    menu = user32.CreatePopupMenu()
                    user32.AppendMenuW(menu, 0x0000, ID_OPEN, tray_ref.open_label)
                    user32.AppendMenuW(menu, 0x0000, ID_QUIT, '退出')
                    pt = POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    user32.SetForegroundWindow(hwnd)
                    user32.TrackPopupMenu(menu, TPM_LEFTALIGN | TPM_BOTTOMALIGN, pt.x, pt.y, 0, hwnd, None)
                    user32.DestroyMenu(menu)
                return 0
            if msg == WM_COMMAND:
                cmd_id = wparam & 0xFFFF
                if cmd_id == ID_OPEN and tray_ref.on_open:
                    tray_ref.on_open()
                elif cmd_id == ID_QUIT and tray_ref.on_quit:
                    if not tray_ref._exit_thread or not tray_ref._exit_thread.is_alive():
                        tray_ref._exit_thread = threading.Thread(
                            target=tray_ref.on_quit, name='manager-tray-exit', daemon=True)
                        tray_ref._exit_thread.start()
                return 0
            if msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        class_name = self.window_class
        wc = WNDCLASSW()
        wc.lpfnWndProc = wndproc
        wc.hInstance = hinstance
        wc.lpszClassName = class_name
        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM
        shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        user32.RegisterClassW(ctypes.byref(wc))

        hwnd = user32.CreateWindowExW(0, class_name, self.tooltip, 0, 0, 0, 0, 0, 0, 0, hinstance, 0)
        self._hwnd = hwnd
        custom_hicon = None
        if ICON_PATH.is_file():
            cx = user32.GetSystemMetrics(SM_CXSMICON) or 16
            cy = user32.GetSystemMetrics(SM_CYSMICON) or 16
            custom_hicon = user32.LoadImageW(0, str(ICON_PATH), IMAGE_ICON, cx, cy, LR_LOADFROMFILE)
            if not custom_hicon:
                custom_hicon = None
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAY
        nid.hIcon = custom_hicon if custom_hicon else user32.LoadIconW(0, IDI_APPLICATION)
        nid.szTip = self.tooltip[:127]
        shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
        try:
            msg = wintypes.MSG()
            while not self._stop_event.is_set() and user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            if custom_hicon:
                user32.DestroyIcon(custom_hicon)
            self._hwnd = None
