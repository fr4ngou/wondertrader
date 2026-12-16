"""跨平台模拟 Win32 API，检查窗口生命周期和后台任务交互。"""
from concurrent.futures import Future
import ctypes
from importlib.util import module_from_spec, spec_from_file_location
from itertools import count
from pathlib import Path
import sys
from unittest.mock import Mock, call

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'apps/guanheng_manager'))
from guanheng_manager.connections import adapter_imports


@pytest.fixture
def ui(monkeypatch, tmp_path):
    adapter_imports()
    dll = {name: Mock() for name in ('user32', 'kernel32', 'gdi32')}
    monkeypatch.setattr(ctypes, 'WinDLL', lambda name, **kw: dll[name], raising=False)
    monkeypatch.setattr(ctypes, 'WINFUNCTYPE', ctypes.CFUNCTYPE, raising=False)
    spec = spec_from_file_location('guanheng_manager._native_test',
        Path(__file__).resolve().parents[3] / 'apps/guanheng_manager/guanheng_manager/win32_launcher.py')
    ui = module_from_spec(spec)
    spec.loader.exec_module(ui)
    dll['kernel32'].GetModuleHandleW.return_value = 0x100000001
    ui.user.LoadCursorW.return_value = ui.user.LoadIconW.return_value = 10
    ui.user.CreateWindowExW.side_effect = count(0x100000002)
    ui.user.GetDpiForWindow.return_value = 144
    def monitor(_, pointer):
        pointer._obj.work = ui.W.RECT(0, 0, 2400, 1600)
        return 1
    ui.user.GetMonitorInfoW.side_effect = monitor
    ui.gdi.CreateFontW.return_value = 100
    app = Mock(private=tmp_path)
    app.mock = True
    ui.panel = ui.Panel(app, Mock())
    ui.panel.create()
    return ui


def test_native_window_and_wake(ui, monkeypatch):
    from manager import tray
    monkeypatch.setattr(tray, 'allow_foreground', Mock())
    p, api = ui.panel, ui.user
    main = api.CreateWindowExW.call_args_list[0].args
    assert '模拟验证' in main[2]
    assert not main[3] & (0x40000 | 0x10000)  # WS_THICKFRAME, WS_MAXIMIZEBOX
    assert api.SetWindowPos.call_args_list[0].args[2:6] == (852, 563, 696, 474)
    p.proc(p.hwnd, 0x10, 0, 0)
    api.ShowWindow.assert_called_with(p.hwnd, 0)
    api.DestroyWindow.assert_not_called()
    api.FindWindowW.return_value = p.hwnd
    ui.wake(p.app.private)
    api.FindWindowW.assert_called_with(main[1], None)
    api.PostMessageW.assert_called_with(p.hwnd, ui.SHOW, 0, 0)
    p.proc(p.hwnd, ui.SHOW, 0, 0)
    api.SetForegroundWindow.assert_called_once_with(p.hwnd)


def test_controls_and_confirmed_exit(ui):
    p, api = ui.panel, ui.user
    p.display(dict(version=1, port=18120, active_port=18120,
                   server=dict(pid=456, state='ready', desired=True, reason='')))
    assert call(p.control('port'), False) in api.EnableWindow.call_args_list
    assert call(p.control('open'), True) in api.EnableWindow.call_args_list
    api.MessageBoxW.return_value = 2
    p.proc(p.hwnd, ui.QUIT, 0, 0)
    p.pool.submit.assert_not_called()
    api.MessageBoxW.return_value = 1
    future = p.pool.submit.return_value = Future()
    p.proc(p.hwnd, ui.QUIT, 0, 0)
    p.pool.submit.assert_called_once_with(p.app.tray_exit)
    p.poll()
    api.DestroyWindow.assert_not_called()
    future.set_result(None)
    p.poll()
    api.DestroyWindow.assert_called_once_with(p.hwnd)


def test_log_and_failed_refresh(ui):
    p, api = ui.panel, ui.user
    future = p.pool.submit.return_value = Future()
    p.command(105)
    assert p.expanded
    api.ShowWindow.assert_called_with(p.control('output'), 5)
    future.set_result('Server PID: 12\nready')
    p.pool.submit.return_value = Future()
    p.poll()
    assert call(p.control('output'), 'Server PID: 12\r\nready') in api.SetWindowTextW.call_args_list
    p.refresh.set_exception(OSError())
    p.poll()
    assert call(p.control('state'), '状态未知') in api.SetWindowTextW.call_args_list
    assert call(p.control('open'), False) in api.EnableWindow.call_args_list
    p.command(105)
    api.ShowWindow.assert_called_with(p.control('output'), 0)
