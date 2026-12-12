"""Windows system tray integration and Edge --app launcher without external dependencies."""
from __future__ import annotations

import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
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
        hinstance = kernel32.GetModuleHandleW(None)
        user32.LoadImageW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.UINT]
        user32.LoadImageW.restype = wintypes.HICON
        user32.DestroyIcon.argtypes = [wintypes.HICON]
        user32.DestroyIcon.restype = wintypes.BOOL

        WNDPROC = ctypes.WINFUNCTYPE(wintypes.LPARAM, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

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
                    tray_ref.on_open()
                elif lparam == WM_RBUTTONUP:
                    menu = user32.CreatePopupMenu()
                    user32.AppendMenuW(menu, 0x0000, ID_OPEN, tray_ref.open_label)
                    user32.AppendMenuW(menu, 0x0000, ID_QUIT, '完全退出管理器')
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
                    tray_ref.on_quit()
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
