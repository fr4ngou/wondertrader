"""在登录 QMT 的 Windows 账户启动本机 Web/托盘管理器。"""
import argparse
from pathlib import Path
import sys
import traceback


def enable_windows_dpi():
    """在 Windows 下声明系统 DPI 感知。"""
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
        set_context(ctypes.c_void_p(-2))


def _report_startup_error(state_root: Path, exc: Exception):
    log_path = state_root / 'manager-startup-error.log'
    try:
        state_root.mkdir(parents=True, exist_ok=True)
        with open(log_path, 'a', encoding='utf-8') as stream:
            stream.write(traceback.format_exc() + '\n')
    except OSError:
        pass
    msg = f'QMT Proxy 管理器启动失败，请确认程序目录可写且配置库未损坏。\n\n{exc}\n\n错误日志：{log_path}'
    if sys.platform == 'win32':
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, 'QMT Proxy 管理器启动失败', 0x10)
            return
        except Exception:
            pass
    sys.stderr.write(msg + '\n')


def main(argv=None):
    enable_windows_dpi()
    cli = argparse.ArgumentParser(description='QMT Proxy 多实例管理器')
    cli.add_argument('--minimized', action='store_true', help='仅驻留系统托盘并执行随管理器启动，不弹出主窗口')
    cli.add_argument('--no-browser', action='store_true', help='不自动拉起浏览器应用窗口')
    cli.add_argument('--no-tray', action='store_true', help='不注册系统托盘图标')
    cli.add_argument('--port', type=int, default=0, help='本机管理 HTTP 服务端口（默认自动分配）')
    args = cli.parse_args(argv)

    adapter = Path(__file__).resolve().parent
    connector = adapter.parents[1] / 'connectors/qmt_shm'
    sys.path[:0] = [str(adapter), str(connector / 'agent'), str(connector / 'host')]
    from manager.desktop import Manager
    from manager.setup import ROOT, working_root

    try:
        manager = Manager(
            minimized=args.minimized,
            no_browser=args.no_browser,
            no_tray=args.no_tray,
            port=args.port,
        )
        manager.run()
    except Exception as exc:
        _report_startup_error(working_root(ROOT), exc)
        sys.exit(1)


if __name__ == '__main__':
    main()
