"""在登录 QMT 的 Windows 账户启动本机管理器。"""
from pathlib import Path
import sys


def main():
    import tkinter as tk
    adapter = Path(__file__).resolve().parent
    connector = adapter.parents[1] / 'connectors/qmt_shm'
    sys.path[:0] = [str(adapter), str(connector/'agent'), str(connector/'host')]
    from manager.desktop import Manager
    app = tk.Tk()
    Manager(app)
    app.mainloop()


if __name__ == '__main__':
    main()
