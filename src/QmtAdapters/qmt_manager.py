"""在登录 QMT 的 Windows 账户启动本机管理器。"""
from pathlib import Path
import sys


def enable_windows_dpi():
    """Tk 8.6 按启动桌面的系统 DPI 排版，须在创建任何窗口前声明。"""
    if sys.platform != 'win32':
        return
    import ctypes
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    try:
        set_context = user32.SetProcessDpiAwarenessContext
    except AttributeError:
        user32.SetProcessDPIAware()
    else:
        set_context.argtypes = [ctypes.c_void_p]
        set_context(ctypes.c_void_p(-2))  # DPI_AWARENESS_CONTEXT_SYSTEM_AWARE


def main():
    enable_windows_dpi()
    import sqlite3
    import tkinter as tk
    from tkinter import messagebox
    adapter = Path(__file__).resolve().parent
    connector = adapter.parents[1] / 'connectors/qmt_shm'
    sys.path[:0] = [str(adapter), str(connector/'agent'), str(connector/'host')]
    from manager.desktop import Manager
    app = tk.Tk()
    try:
        Manager(app)
    except (OSError, sqlite3.Error) as exc:
        messagebox.showerror('管理器启动失败', f'请确认程序目录可写且实例登记库可访问。\n{exc}', parent=app)
        app.destroy()
        return
    app.mainloop()


if __name__ == '__main__':
    main()
