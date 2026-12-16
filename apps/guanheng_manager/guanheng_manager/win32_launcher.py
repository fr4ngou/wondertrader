"""观衡 Windows 启动器。窗口、托盘和重复唤醒都由本机 Win32 消息驱动。"""

from concurrent.futures import ThreadPoolExecutor
import ctypes as C
from ctypes import wintypes as W
import os
from time import monotonic, sleep

from . import desktop


# 只在 Windows 桌面入口加载。HWND、消息参数及返回值均保留指针宽度。
user = C.WinDLL('user32', use_last_error=True)
gdi = C.WinDLL('gdi32', use_last_error=True)
kernel = C.WinDLL('kernel32', use_last_error=True)
P = C.c_void_p
I = C.c_int
H = W.HWND
S = W.LPCWSTR
MESSAGE = (H, W.UINT, W.WPARAM, W.LPARAM)
WNDPROC = C.WINFUNCTYPE(W.LPARAM, *MESSAGE)


class WindowClass(C.Structure):
    _fields_ = [('style', W.UINT), ('proc', WNDPROC), ('class_bytes', I), ('window_bytes', I),
                ('instance', W.HINSTANCE), ('icon', W.HICON), ('cursor', W.HANDLE),
                ('brush', W.HBRUSH), ('menu', S), ('name', S)]


class MonitorInfo(C.Structure):
    _fields_ = [('size', W.DWORD), ('screen', W.RECT), ('work', W.RECT), ('flags', W.DWORD)]


def bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.argtypes, fn.restype = args, result
    return fn


bind(kernel, 'GetModuleHandleW', H, S)
bind(user, 'RegisterClassW', W.ATOM, C.POINTER(WindowClass))
bind(user, 'UnregisterClassW', I, S, H)
bind(user, 'CreateWindowExW', H, W.DWORD, S, S, W.DWORD, I, I, I, I, H, W.HMENU, H, P)
bind(user, 'DefWindowProcW', W.LPARAM, *MESSAGE)
bind(user, 'PostMessageW', I, *MESSAGE)
bind(user, 'SendMessageW', W.LPARAM, *MESSAGE)
bind(user, 'FindWindowW', H, S, S)
bind(user, 'GetWindowThreadProcessId', W.DWORD, H, C.POINTER(W.DWORD))
bind(user, 'LoadCursorW', H, H, P)
bind(user, 'LoadIconW', H, H, P)
bind(user, 'GetMessageW', I, C.POINTER(W.MSG), H, W.UINT, W.UINT)
bind(user, 'IsDialogMessageW', I, H, C.POINTER(W.MSG))
bind(user, 'TranslateMessage', I, C.POINTER(W.MSG))
bind(user, 'DispatchMessageW', W.LPARAM, C.POINTER(W.MSG))
bind(user, 'MessageBoxW', I, H, S, S, W.UINT)
bind(user, 'GetSysColorBrush', H, I)
bind(user, 'ShowWindow', I, H, I)
bind(user, 'DestroyWindow', I, H)
bind(user, 'SetForegroundWindow', I, H)
bind(user, 'SetTimer', W.WPARAM, H, W.WPARAM, W.UINT, P)
bind(user, 'EnableWindow', I, H, I)
bind(user, 'SetWindowTextW', I, H, S)
bind(user, 'GetWindowTextW', I, H, W.LPWSTR, I)
bind(user, 'GetWindowRect', I, H, C.POINTER(W.RECT))
bind(user, 'SetWindowPos', I, H, H, I, I, I, I, W.UINT)
bind(user, 'MonitorFromWindow', H, H, W.DWORD)
bind(user, 'GetMonitorInfoW', I, H, C.POINTER(MonitorInfo))
bind(user, 'GetDpiForWindow', W.UINT, H)
bind(user, 'AdjustWindowRectExForDpi', I, C.POINTER(W.RECT), W.DWORD, I, W.DWORD, W.UINT)
bind(gdi, 'CreateFontW', H, *([I] * 5 + [W.DWORD] * 8 + [S]))
bind(gdi, 'DeleteObject', I, H)
bind(gdi, 'SetTextColor', W.DWORD, H, W.DWORD)
bind(gdi, 'SetBkMode', I, H, I)

SHOW, QUIT = 0x8001, 0x8002  # WM_APP
STYLE = 0x02CA0000  # WS_CLIPCHILDREN | WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX
TITLE = '观衡启动器'
STOP_NOTICE = ('Web 将暂时无法访问。市场观察、采集、WtMonSvr 和已有策略继续运行。'
               '服务端恢复前，三个基础服务暂停守护。')
STATES = dict(ready='运行中', starting='启动中', stopping='停止中', stopped='已停止',
              degraded='未就绪', backoff='等待重试', unknown='待核实', stop_timeout='停止超时',
              circuit_open='启动失败', unconfigured='未配置')


def checked(result):
    if not result:
        raise C.WinError(C.get_last_error())
    return result


def class_name(private):
    return 'GuanhengLauncher.' + private.name


def wake(private):
    from manager.tray import allow_foreground

    # 首个进程可能刚拿到部署锁，还没创建窗口。
    for _ in range(60):
        hwnd = user.FindWindowW(class_name(private), None)
        if hwnd:
            pid = W.DWORD()
            checked(user.GetWindowThreadProcessId(hwnd, C.byref(pid)))
            allow_foreground(pid.value)
            checked(user.PostMessageW(hwnd, SHOW, 0, 0))
            return
        sleep(.05)
    raise RuntimeError('此部署已在运行，未找到桌面窗口。请检查是否以无界面模式启动。')


def open_web(app):
    url = app.web_url()
    try:
        os.startfile(url)
    except OSError:
        # 系统错误可能带完整 URL，不把一次性票据放入对话框或日志。
        raise RuntimeError('无法打开观衡 Web，请检查 Windows 默认浏览器。') from None


class Panel:
    def __init__(self, app, pool):
        self.app, self.pool = app, pool
        self.title = TITLE + ('（模拟验证）' if app.mock else '')
        self.instance = kernel.GetModuleHandleW(None)
        self.callback = WNDPROC(self.proc)
        self.controls = {}
        self.fonts = []
        self.expanded = self.busy = self.confirming = False
        self.version = self.info = self.pending = self.refresh = None
        self.next_update = 0
        self.hwnd = None

    def create(self):
        name = class_name(self.app.private)
        wc = WindowClass(proc=self.callback, instance=self.instance, name=name,
                         cursor=user.LoadCursorW(None, 32512), icon=user.LoadIconW(None, 32512),
                         brush=6)  # COLOR_WINDOW + 1
        checked(user.RegisterClassW(C.byref(wc)))
        self.hwnd = checked(user.CreateWindowExW(0, name, self.title, STYLE, 0, 0, 1, 1,
                                                  None, None, self.instance, None))
        # 坐标为 96 DPI 下的客户区尺寸。按钮和编辑框保留系统键盘及辅助功能行为。
        self.add('title', 'STATIC', 'Guanheng Server', (22, 19, 286, 33), font=1)
        self.add('state', 'STATIC', '正在检查', (303, 24, 137, 24), flags=2, font=2)
        self.add('address', 'STATIC', '', (23, 56, 420, 23))
        self.add('open', 'BUTTON', '打开观衡 Web', (22, 91, 242, 40), flags=1, command=101)
        self.add('toggle', 'BUTTON', '启动服务端', (276, 91, 166, 40), command=102)
        self.add('separator', 'STATIC', '', (22, 150, 420, 2), flags=0x10)
        self.add('caption', 'STATIC', '服务端口', (23, 174, 87, 23))
        self.add('port', 'EDIT', '', (115, 168, 117, 32), flags=0x2001, border=True)
        user.SendMessageW(self.control('port'), 0xC5, 5, 0)  # EM_SETLIMITTEXT
        self.add('save', 'BUTTON', '保存端口', (244, 168, 101, 32), command=103)
        self.add('auto', 'BUTTON', ' Windows 登录时启动', (23, 213, 295, 28), flags=3, command=104)
        self.add('log', 'BUTTON', '展开启动日志', (22, 264, 132, 32), command=105)
        self.add('detail', 'STATIC', '', (168, 263, 276, 48))
        self.add('output', 'EDIT', '', (22, 313, 420, 190), flags=0x00200844, border=True)
        self.layout(center=True)
        self.enable()
        checked(user.SetTimer(self.hwnd, 1, 150, None))

    def add(self, key, kind, text, rect, *, flags=0, command=0, font=0, border=False):
        style = 0x50000000 | flags  # WS_CHILD | WS_VISIBLE
        if kind != 'STATIC':
            style |= 0x10000  # WS_TABSTOP
        handle = checked(user.CreateWindowExW(0x200 if border else 0, kind, text, style,
                                              0, 0, 0, 0, self.hwnd, command, self.instance, None))
        self.controls[key] = handle, rect, font

    def control(self, name):
        return self.controls[name][0]

    def layout(self, center=False, suggested=None):
        dpi = user.GetDpiForWindow(self.hwnd) or 96
        def px(number):
            return round(number * dpi / 96)

        mi = MonitorInfo(size=C.sizeof(MonitorInfo))
        checked(user.GetMonitorInfoW(user.MonitorFromWindow(self.hwnd, 2), C.byref(mi)))
        area = mi.work
        box = W.RECT(0, 0, px(464), px(316))
        checked(user.AdjustWindowRectExForDpi(C.byref(box), STYLE, False, 0, dpi))
        width, height = box.right - box.left, box.bottom - box.top
        extra = max(0, min(px(208), area.bottom - area.top - height)) if self.expanded else 0
        height += extra
        old = W.RECT()
        user.GetWindowRect(self.hwnd, C.byref(old))
        origin = suggested or old
        x, y = origin.left, origin.top
        if center:
            x = (area.left + area.right - width) // 2
            y = (area.top + area.bottom - height) // 2
        user.SetWindowPos(self.hwnd, None, max(area.left, min(x, area.right-width)),
                          max(area.top, min(y, area.bottom-height)), width, height, 0x14)
        old_fonts = self.fonts
        self.fonts = [checked(gdi.CreateFontW(-px(size), 0, 0, 0, weight, 0, 0, 0, 1, 0, 0, 5, 0,
                                             'Microsoft YaHei UI'))
                      for size, weight in ((14, 400), (21, 600), (15, 600))]
        for key, (handle, rect, font) in self.controls.items():
            x, y, width, height = map(px, rect)
            if key == 'output':
                height = max(0, extra - px(18))
                user.ShowWindow(handle, 5 if self.expanded else 0)
            user.SetWindowPos(handle, None, x, y, width, height, 0x14)
            user.SendMessageW(handle, 0x30, self.fonts[font], 1)  # WM_SETFONT
        for font in old_fonts:
            gdi.DeleteObject(font)

    def show(self):
        user.ShowWindow(self.hwnd, 9)  # SW_RESTORE
        user.SetForegroundWindow(self.hwnd)
        self.next_update = 0

    def enable(self):
        unit = self.info['server'] if self.info else {}
        state = unit.get('state')
        self.running = bool(unit.get('pid') or (unit.get('desired') and state != 'circuit_open'))
        available = bool(unit) and not self.busy
        can_edit = available and not self.running
        for key, enabled in [('open', available and state == 'ready'), ('toggle', available and state != 'stopping'),
                             ('port', can_edit), ('save', can_edit), ('log', not self.busy), ('auto', not self.busy and not self.app.mock)]:
            user.EnableWindow(self.control(key), enabled)
        if not self.busy:
            user.SetWindowTextW(self.control('toggle'), '停止服务端' if self.running else '启动服务端')

    def display(self, data):
        self.info = data
        unit = data['server']
        if self.version != data['version']:
            self.version = data['version']
            user.SetWindowTextW(self.control('port'), str(data['port']))
        user.SetWindowTextW(self.control('state'), STATES.get(unit['state'], '待核实'))
        user.SetWindowTextW(self.control('address'), f"http://127.0.0.1:{data['active_port'] or data['port']}")
        self.enable()
        hint = '停止服务端后可修改端口' if self.running else ''
        user.SetWindowTextW(self.control('detail'), unit['reason'] or hint)

    def submit(self, operation, fn, *args):
        if self.busy:
            return
        self.refresh = None  # 操作前的状态不能覆盖操作结果
        self.busy = True
        self.enable()
        if operation in ('stop', 'quit', 'start'):
            user.SetWindowTextW(self.control('state'), '启动中' if operation == 'start' else '停止中')
        self.pending = operation, self.pool.submit(fn, *args)

    def poll(self):
        # 后台串行处理可能阻塞的进程操作，所有窗口更新留在 GUI 线程。
        if self.pending and self.pending[1].done():
            op, result = self.pending
            self.pending, self.busy = None, False
            self.next_update = 0
            try:
                value = result.result()
                if op == 'quit':
                    user.DestroyWindow(self.hwnd)
                    return
                if op == 'auto':
                    user.SendMessageW(self.control('auto'), 0xF1, int(value['enabled']), 0)
                if op == 'log':
                    user.SetWindowTextW(self.control('output'), value.replace('\r\n', '\n').replace('\n', '\r\n'))
                    user.SendMessageW(self.control('output'), 0xB1, -1, -1)
                    user.SendMessageW(self.control('output'), 0x115, 7, 0)
            except Exception as error:
                self.show()
                user.MessageBoxW(self.hwnd, str(error), self.title, 0x10)
            self.enable()
        if self.refresh and self.refresh.done():
            result, self.refresh = self.refresh, None
            if not self.busy:
                try:
                    self.display(result.result())
                except Exception:
                    self.info = None
                    self.enable()
                    user.SetWindowTextW(self.control('state'), '状态未知')
                    user.SetWindowTextW(self.control('address'), '')
                    user.SetWindowTextW(self.control('detail'), '请检查配置或启动日志')
        if not self.refresh and not self.busy and monotonic() >= self.next_update:
            self.refresh = self.pool.submit(self.app.status)
            self.next_update = monotonic() + 1.5

    def confirm(self, quit_app):
        if self.busy or self.confirming:
            return
        self.confirming = True
        try:
            self.show()
            question = '停止 Guanheng Server 并退出启动器？' if quit_app else '停止 Guanheng Server？'
            if user.MessageBoxW(self.hwnd, question + '\n\n' + STOP_NOTICE, self.title, 0x121) == 1:
                self.submit('quit' if quit_app else 'stop', self.app.tray_exit if quit_app else self.app.stop_server)
        finally:
            self.confirming = False

    def command(self, key):
        if self.busy:
            return
        if key == 101:
            self.submit('open', open_web, self.app)
        elif key == 102:
            if self.running:
                self.confirm(False)
            else:
                self.submit('start', self.app.start_server)
        elif key == 103:
            value = C.create_unicode_buffer(16)
            user.GetWindowTextW(self.control('port'), value, len(value))
            if not value.value.isascii() or not value.value.isdigit() or not 1 <= int(value.value) <= 65535:
                user.MessageBoxW(self.hwnd, '请输入 1 到 65535 之间的端口。', self.title, 0x30)
                return
            self.submit('save', self.app.save_port, int(value.value), self.version)
        elif key == 104:
            enabled = user.SendMessageW(self.control('auto'), 0xF0, 0, 0) == 1
            user.SendMessageW(self.control('auto'), 0xF1, int(not enabled), 0)
            self.submit('auto', desktop.autostart, self.app, enabled)
        elif key == 105:
            self.expanded = not self.expanded
            self.layout()
            user.SetWindowTextW(self.control('log'), '收起启动日志' if self.expanded else '展开启动日志')
            if self.expanded:
                self.submit('log', self.app.log)
        elif key == 2:  # Esc
            user.ShowWindow(self.hwnd, 0)

    def proc(self, hwnd, msg, wp, lp):
        if msg == 0x10:  # WM_CLOSE
            user.ShowWindow(hwnd, 0)
            return 0
        if msg == 2:  # WM_DESTROY
            user.PostQuitMessage(0)
            return 0
        if msg == SHOW:
            self.show()
            return 0
        if msg == QUIT:
            self.confirm(True)
            return 0
        if msg == 0x111 and wp >> 16 == 0:  # WM_COMMAND / BN_CLICKED
            self.command(wp & 0xFFFF)
            return 0
        if msg == 0x113:  # WM_TIMER
            self.poll()
            return 0
        if msg == 0x2E0 and self.fonts:  # WM_DPICHANGED
            self.layout(suggested=W.RECT.from_address(lp))
            return 0
        if msg == 0x138:  # WM_CTLCOLORSTATIC
            if self.info and lp == self.control('state'):
                color = 0x646C0B if self.info['server']['state'] == 'ready' else 0x175C96
                gdi.SetTextColor(wp, color)
            gdi.SetBkMode(wp, 1)
            return user.GetSysColorBrush(5)
        return user.DefWindowProcW(hwnd, msg, wp, lp)


def run(app, minimized):
    # pythonw 可能已经有清单，此时保留系统设定。
    if hasattr(user, 'SetProcessDpiAwarenessContext'):
        user.SetProcessDpiAwarenessContext(P(-4))  # PER_MONITOR_AWARE_V2
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix='launcher') as pool:
        panel = Panel(app, pool)
        panel.create()
        icon = desktop.tray(lambda: user.PostMessageW(panel.hwnd, SHOW, 0, 0),
                            lambda: user.PostMessageW(panel.hwnd, QUIT, 0, 0), mock=app.mock)
        app.start()
        try:
            panel.submit('auto', desktop.autostart_status, app)
            if not minimized:
                panel.show()
            msg = W.MSG()
            while True:
                code = user.GetMessageW(C.byref(msg), None, 0, 0)
                if code == -1:
                    raise C.WinError(C.get_last_error())
                if not code:
                    break
                if not user.IsDialogMessageW(panel.hwnd, C.byref(msg)):
                    user.TranslateMessage(C.byref(msg))
                    user.DispatchMessageW(C.byref(msg))
        finally:
            icon.stop()
            app.close()
            for font in panel.fonts:
                gdi.DeleteObject(font)
            user.UnregisterClassW(class_name(app.private), panel.instance)
