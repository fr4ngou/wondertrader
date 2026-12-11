"""QMT 登录会话中的本机桌面。证书、权限、配对和服务控制沿用各自的正式后端。"""
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
from queue import Empty, Queue
import sqlite3
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from proxy import identity, trade_mode
from proxy.activity import read_activity
from .capabilities import MARKET
from .install import digest, install_agent, model_path, _existing
from . import appearance, configuration, network
from .onboarding import SettingsForm, network_fields
from proxy.manifest import verify_manifest
from .runtime import ProxyRuntime, _lease, _load, _save
from .setup import ROOT, ADAPTER, BASE_PROFILE, Instances, new_pair, summary, working_root
from . import collection
from proxy.collection_profile import collection_profile


def timestamp(ms):
    return datetime.fromtimestamp(ms / 1000).strftime('%Y-%m-%d %H:%M:%S') if ms else '尚无记录'


def agent_link_state(status):
    component = (status.get('components') or {}).get('qmt_agent_link')
    return component.get('state') if isinstance(component, dict) else component


AGENT_LINK_LABELS = {
    'ready': '已握手', 'starting': '等待握手', 'faulted': '连接中断', 'closed': '已关闭',
}


class Manager:
    def __init__(self, root):
        self.root = root
        appearance.configure(root)
        root.title('QMT Proxy 管理器')
        scale = root.winfo_fpixels('1i') / 96 if root.tk.call('tk','windowingsystem') == 'win32' else 1
        width = min(round(1000*scale), max(1, root.winfo_screenwidth()-32))
        height = min(round(670*scale), max(1, root.winfo_screenheight()-86))
        root.geometry(f'{width}x{height}')
        root.minsize(min(width,round(780*scale)), min(height,round(520*scale)))
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.work_root = working_root(ROOT)
        legacy = ROOT / 'manager-data'
        registry = legacy if (legacy / 'instances.sqlite3').is_file() else self.work_root / 'manager-data'
        self.db = Instances(registry)
        self.events = Queue()
        self.busy = False
        self.power_action = None
        self.restart_generation = None
        self.record = None
        self.form = None
        self.account_form = None
        self.certificates = {}
        self.runtime = None
        self.collection_process = None
        self.collection_config = registry / 'collection.json'
        self.projection = {}
        self.config = {}
        self.notice = tk.StringVar()
        self.switch_images = appearance.switch_images(root)
        self.shell = ttk.Frame(root)
        header = ttk.Frame(self.shell, style='Header.TFrame', padding=(18, 10))
        self.header = header
        header.pack(fill='x')
        ttk.Label(header,text='QMT Proxy',style='Brand.TLabel').pack(side='left',padx=(0,14))
        self.page_title = ttk.Label(header, text='运行状态', style='Header.TLabel')
        self.page_title.pack(side='left')
        self.navigation = ttk.Button(header, text='设置', command=self.command('打开设置', self.toggle_settings))
        self.navigation.pack(side='right')
        main = ttk.Frame(self.shell, style='Canvas.TFrame', padding=(14, 10, 14, 10))
        self.main = main
        main.pack(fill='both', expand=True)
        self.overview = ttk.Frame(main, padding=(16, 12))
        self.settings_page = ttk.Frame(main)
        rail = ttk.Frame(self.settings_page, padding=(8, 10))
        rail.pack(side='left', fill='y')
        self._button_column(rail, '←  运行状态', self.toggle_settings)
        ttk.Separator(rail).pack(fill='x', pady=10)
        ttk.Separator(self.settings_page, orient='vertical').pack(side='left', fill='y')
        detail = ttk.Frame(self.settings_page, padding=(18, 12))
        detail.pack(side='left', fill='both', expand=True)
        self.section = tk.StringVar(value='账户与能力')
        self.sections = {}
        for name in ('账户与能力','QMT Agent','客户端与权限','网络设置','常规','全推采集'):
            panel = ttk.Frame(detail)
            self.sections[name] = panel
            ttk.Label(panel, text=name, style='Header.TLabel').pack(anchor='w', pady=(0, 12))
            ttk.Radiobutton(rail, text=name, variable=self.section, value=name, style='Nav.TRadiobutton',
                            command=self.select_section).pack(fill='x', pady=1)
        self.select_section()
        general = self.sections['常规']
        startup = ttk.Frame(general)
        startup.pack(anchor='w',pady=(0,12))
        self.login_switch = self.switch(startup, '登录时启动 Proxy', self.autostart)
        ttk.Separator(general).pack(fill='x',pady=(0,12))
        ttk.Label(general,text='部署配置',style='Section.TLabel').pack(anchor='w')
        files = ttk.Frame(general)
        files.pack(anchor='w',pady=8)
        self._button(files, '导入配置', self.import_settings)
        self._button(files, '导出配置', self.export_settings)
        account_panel, agent, clients, network_panel, _, capture = self.sections.values()
        self.build_collection_page(capture)
        network_page = ttk.Frame(network_panel)
        network_page.pack(fill='x')
        account = ttk.Frame(account_panel)
        account.pack(fill='x')
        account.columnconfigure(1, weight=1)
        self.account_environment = appearance.value_row(account,0,'已生效的账户环境')
        self.account_number = appearance.value_row(account,1,'已绑定账户')
        ttk.Separator(account_panel).pack(fill='x', pady=12)
        self.live_mode = ttk.Frame(account_panel)
        self.live_mode.pack(fill='x')
        mode = ttk.Frame(self.live_mode)
        mode.pack(anchor='w')
        self.write_switch = self.switch(mode, '交易写入', self.edit_trade_mode)
        ttk.Label(self.live_mode, text='开启后允许获此账户授权的客户端下单和撤单。', style='Muted.TLabel').pack(anchor='w', pady=8)
        self.trade_reason = ttk.Label(self.live_mode, wraplength=420)
        self.trade_reason.pack(anchor='w')
        self.account_panel = account_panel
        self.build_overview(self.overview)
        self.build_network_page(network_page)
        ttk.Label(agent, text='在 QMT 中准备模型', style='Section.TLabel').pack(anchor='w')
        paths = ttk.Frame(agent, padding=(0, 8))
        paths.pack(fill='x')
        paths.columnconfigure(1, weight=1)
        self.agent_paths = [appearance.value_row(paths, row, label)
                            for row, label in enumerate(('QMT 安装目录', '模型文件', '配对脚本'))]
        self.agent_install_hint = tk.StringVar()
        ttk.Label(agent, textvariable=self.agent_install_hint, wraplength=700, justify='left').pack(anchor='w', pady=(0, 8))
        actions = ttk.Frame(agent)
        actions.pack(anchor='w', pady=(0, 16))
        self._button(actions, '安装 / 更新 QMT Agent', self.install, primary=True)
        self._button(actions, '模型与部署路径', self.model_settings)
        self._button(actions, '核验已安装文件', self.check_install)
        ttk.Separator(agent).pack(fill='x', pady=(0, 12))
        ttk.Label(agent, text='在 QMT 中运行', style='Section.TLabel').pack(anchor='w')
        ttk.Label(agent, wraplength=620, justify='left', text='安装完成后，在 QMT「模型研究」重新打开同名模型，'
                  '选择终端内置 Python，点击「运行」。在管理器首页查看 Agent 握手状态。').pack(anchor='w', pady=6)

        columns = ('id','rights','expiry','activity')
        self.clients = ttk.Treeview(clients, columns=columns, show='headings', height=9)
        for key, label, width in zip(columns, ('客户端 ID','授权','有效期（UTC）','活动'), (256,185,140,148)):
            self.clients.heading(key,text=label)
            self.clients.column(key,width=width,stretch=True)
        self.clients.pack(fill='x')
        actions = ttk.Frame(clients)
        actions.pack(anchor='w',pady=10)
        self._button(actions,'签发证书',lambda:self.issue(False))
        self._button(actions,'轮换选中证书',lambda:self.issue(True))
        self._button(actions,'撤销选中证书',self.revoke)
        self._button(actions,'查看授权记录',self.audit)
        self.client_note = tk.StringVar()
        self.clients.bind('<<TreeviewSelect>>',self.client_details)
        ttk.Label(clients,textvariable=self.client_note,wraplength=815,justify='left').pack(anchor='w')
        self.footer = ttk.Label(root,textvariable=self.notice,wraplength=760,padding=(8,4))
        self.notice.trace_add('write',self.show_notice)
        self.reload()
        root.after(120,self.poll)
        root.after(3000,self.tick)

    def show_notice(self, *_):
        if self.notice.get():
            self.footer.pack(side='bottom',fill='x')
        else:
            self.footer.pack_forget()

    def _button_column(self, parent, label, fn):
        ttk.Button(parent, text=label, command=self.command(label,fn)).pack(fill='x', pady=2)

    def select_section(self):
        for page in self.sections.values():
            page.pack_forget()
        self.sections[self.section.get()].pack(fill='both', expand=True)

    def show_page(self, settings):
        self.overview.pack_forget()
        self.settings_page.pack_forget()
        page = self.settings_page if settings else self.overview
        page.pack(fill='both', expand=True)
        if settings:
            self.header.pack_forget()
        else:
            self.header.pack(fill='x', before=self.main)

    def toggle_settings(self):
        self.notice.set('')
        self.show_page(not self.settings_page.winfo_manager())

    def switch(self, parent, label, action):
        button = ttk.Button(parent, text=label, image=self.switch_images, compound='left',
                            state='disabled', command=self.command(label, action))
        button.pack(side='left', padx=(4, 0))
        return button

    def build_overview(self, page):
        chain = ttk.Frame(page)
        chain.pack(fill='x', pady=(4, 10))
        self.status_cards = {}
        for i, (key, title) in enumerate((('WT 客户端','WT 客户端'), ('Proxy 服务','QMT Proxy'), ('QMT Agent','QMT Agent'))):
            col = 2*i
            chain.columnconfigure(col, weight=1, uniform='node')
            node = ttk.Frame(chain, style='Node.TFrame', padding=(12, 14))
            node.grid(row=0,column=col,sticky='nsew')
            appearance.node_icon(node,('client','proxy','agent')[i]).pack(pady=(0,4))
            ttk.Label(node,text=title,style='Node.TLabel').pack(anchor='center')
            value = ttk.Label(node,text='—',style='Neutral.Card.TLabel')
            value.pack(anchor='center', pady=(6,0))
            self.status_cards[key] = value
            if i < 2:
                link = ttk.Frame(chain)
                link.grid(row=0,column=col+1,padx=6)
                ttk.Label(link,text='⟷',style='Section.TLabel').pack()
                ttk.Label(link,text=('gRPC · mTLS','共享内存')[i],style='Muted.TLabel').pack()
        summary = ttk.Frame(page)
        summary.pack(fill='x', pady=(8, 12))
        for key, label in [('配对账户环境','账户环境'),('交易模式','交易模式'),('当前监听','监听地址')]:
            ttk.Label(summary,text=label,style='Muted.TLabel').pack(side='left',padx=(0,4))
            value = ttk.Label(summary,text='—')
            value.pack(side='left',padx=(0,16))
            self.status_cards[key] = value
        ttk.Separator(page).pack(fill='x')
        actions = ttk.Frame(page)
        actions.pack(fill='x', pady=(10, 8))
        ttk.Label(actions, text='最近成功调用', style='Section.TLabel').pack(side='left')
        self.power = ttk.Button(actions, text='Proxy 服务', command=self.command('Proxy 服务', self.toggle_power))
        self.power.pack(side='right')
        ttk.Button(actions,text='刷新',command=self.command('刷新', self.refresh)).pack(side='right', padx=4)

        table = ttk.Frame(page)
        table.pack(fill='both', expand=True)
        self.activity = ttk.Treeview(table, columns=('feature','operation', 'time'), show='headings', height=3)
        for key, title in [('feature','功能'), ('operation', '调用接口'), ('time', '本机时间')]:
            self.activity.heading(key, text=title, anchor='w')
            self.activity.column(key, anchor='w')
        scroll = ttk.Scrollbar(table, orient='vertical', command=self.activity.yview)
        self.activity.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right', fill='y')
        self.activity.pack(fill='both', expand=True)
        self.detail_note = ttk.Label(page, style='Muted.TLabel', wraplength=700)

        self.diagnostics = ttk.Label(page, style='Muted.TLabel', wraplength=680)
        ttk.Button(page,text='连接详情',command=self.toggle_diagnostics).pack(anchor='w')

    def toggle_diagnostics(self):
        if self.diagnostics.winfo_manager():
            self.diagnostics.pack_forget()
        else:
            self.diagnostics.pack(anchor='w',pady=(4,0))

    def clear_status(self, message):
        self.power_action = None
        self.power.configure(text='Proxy 服务')
        for switch in (self.power, self.write_switch, self.login_switch):
            switch.state(['!selected', 'disabled'])
        for value in self.status_cards.values():
            value.configure(text='—', style='Neutral.Card.TLabel')
        self.diagnostics.configure(text='—')
        self.detail_note.configure(text=message)
        self.detail_note.pack(anchor='w')
        self.trade_reason.configure(text=message)
        self.activity.delete(*self.activity.get_children())

    def close(self):
        if self.busy:
            self.notice.set('本机管理操作正在执行，完成后可关闭窗口。')
            return
        rt = self.runtime
        if rt is None:
            self.root.destroy()
            return
        try:
            self.require()
            state = rt.status()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            messagebox.showerror('退出管理器', f'无法核实当前 Proxy 状态，请刷新后重试。\n{exc}',parent=self.root)
            return
        if not state['pid'] and state['state'] in ('stopped', 'faulted'):
            self.root.destroy()
            return
        if messagebox.askokcancel('退出管理器','停止 Proxy 并退出管理器？\n当前客户端连接将断开。',
                                  parent=self.root,default=messagebox.CANCEL):
            self.job('正在等待当前 Proxy 停止，完成后自动退出…',
                     lambda: rt.stop_and_wait(state['generation']),
                     lambda _: self.root.after_idle(self.root.destroy))

    def command(self, label, fn):
        def call():
            if self.busy:
                return
            try:
                fn()
            except Exception as exc:
                messagebox.showerror(label,str(exc),parent=self.root)
        return call

    def _button(self, parent, label, fn, primary=False):
        ttk.Button(parent,text=label,command=self.command(label, fn),style='Primary.TButton' if primary else 'TButton').pack(side='left',padx=(4,0))

    def job(self, text, work, done):
        self.busy = True
        for form in (self.form,self.account_form):
            if form is not None:
                form.lock_fields(True)
        for switch in (self.power, self.write_switch, self.login_switch):
            switch.state(['disabled'])
        self.notice.set(text)
        def run():
            try:
                self.events.put((done,work(),None))
            except Exception as exc:
                self.events.put((done,None,str(exc)))
        threading.Thread(target=run,daemon=True).start()

    def poll(self):
        try:
            done, result, error = self.events.get_nowait()
        except Empty:
            pass
        else:
            self.busy = False
            for form in (self.form,self.account_form):
                if form is not None:
                    form.lock_fields(False)
            if error is not None:
                self.notice.set(error)
                messagebox.showerror('操作失败',error,parent=self.root)
            else:
                try:
                    self.notice.set('')
                    done(result)
                except Exception as exc:
                    self.notice.set(str(exc))
            if not self.busy:
                self.refresh()
        self.root.after(120,self.poll)

    def tick(self):
        if not self.busy:
            self.refresh()
            self.refresh_collection()
        self.root.after(3000,self.tick)

    def build_collection_page(self, page):
        form = ttk.Frame(page)
        form.pack(fill='x')
        form.columnconfigure(1, weight=1)
        defaults = collection.defaults(ROOT, self.work_root)
        saved = _load(self.collection_config)
        self.collection_fields = {}
        for i, (name, title) in enumerate((('pair', '采集配对目录'), ('model', 'QMT 采集模型'),
                                            ('contracts', '股票与 ETF 合约资料'), ('adapters', 'QMT 插件运行目录'),
                                            ('data_helper', 'WtDtHelper.dll'), ('work', '采集工作区'),
                                            ('archive', '正式历史目录'), ('port', '本机监听端口'))):
            picker = filedialog.askopenfilename if name in {'contracts', 'data_helper'} else (
                filedialog.askdirectory if name in {'pair', 'work', 'archive', 'adapters'} else None)
            value = saved.get(name, defaults.get(name, 18444))
            if name == 'port' and saved:
                try:
                    value = network.settings(Path(saved['pair']))['port']
                except (OSError, ValueError, KeyError):
                    pass
            self.collection_fields[name] = self.field(form, i, title, str(value), picker)
        self.collection_status = ttk.Label(page, style='Muted.TLabel', wraplength=690, justify='left')
        self.collection_status.pack(anchor='w', pady=8)
        for actions in (
                (('保存 / 生成采集配对', self.save_collection), ('安装采集 Agent', self.install_collection)),
                (('启动采集 Proxy', lambda: self.collection_power(True)),
                 ('停止采集 Proxy', lambda: self.collection_power(False)), ('启动 QuoteFactory', self.start_collection))):
            row = ttk.Frame(page)
            row.pack(anchor='w', pady=4)
            for title, callback in actions:
                self._button(row, title, callback)

    def refresh_collection(self):
        if self.section.get() != '全推采集' or not self.settings_page.winfo_manager():
            return
        try:
            if not self.collection_config.exists():
                self.collection_status.configure(text='尚未配置采集侧。首次安装前请在 QMT 创建并编译独立模型。')
                return
            cfg = collection.settings(self.collection_config)
            state = ProxyRuntime(cfg['pair']).status()
            linked = AGENT_LINK_LABELS.get(agent_link_state(state), '待确认握手')
            day = int(datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d'))
            receipt = _load(cfg['archive'] / f'qmt-archive-{day}.json')
            progress = cfg['work'] / 'quote-factory/capture-status' / f'{day}.log'
            lines = progress.read_text(encoding='ascii').splitlines() if progress.is_file() else []
            last = next((line.split() for line in reversed(lines) if line.startswith('data ')), None)
            latest = timestamp(int(last[1])) if last else '今日尚无记录'
            archive = {'published': '已发布', 'pending': '部分待补'}.get(receipt.get('state'), '等待收盘归档')
            self.collection_status.configure(text=f'{state["detail"]} · {linked}   最近 Tick {latest}   归档 {archive}')
        except (OSError, ValueError, KeyError, sqlite3.Error) as error:
            self.collection_status.configure(text=f'采集侧状态无法读取　{error}')

    def save_collection(self):
        self.require()
        values = {key: var.get().strip() for key, var in self.collection_fields.items()}
        port = int(values.pop('port'))
        if not 1 <= port <= 65535 or port == self.locations()['port']:
            raise ValueError('采集端口须与业务端口不同，且在 1–65535 之间')
        if values['model'].casefold() == self.model.casefold():
            raise ValueError('采集模型须使用与现有业务模型不同的名字')
        model_path(self.qmt, values['model'])
        if any(not Path(values[key]).is_absolute() for key in collection.FIELDS - {'model'}):
            raise ValueError('采集目录使用绝对路径')
        pair = Path(values['pair']).resolve()
        if pair.is_relative_to(self.pair) or self.pair.is_relative_to(pair):
            raise ValueError('采集配对与现有业务配对须独立')
        current = _load(self.collection_config)
        locations = self.locations()
        base = self.active_profile()
        def save():
            if current and current != values:
                old = collection.settings(self.collection_config)
                if ProxyRuntime(old['pair']).status()['pid']:
                    raise ValueError('请先停止旧采集 Proxy')
                if old['work'].exists():
                    with _lease(old['work'] / 'collection.lock') as free:
                        if not free:
                            raise ValueError('请先退出旧行情采集控制台')
            codes = collection.stock_scope(collection.read_contracts(Path(values['contracts'])))
            if not pair.exists():
                capture_profile = collection_profile(base, codes)
                if pair == collection.defaults(ROOT, self.work_root)['pair']:
                    pair.parent.mkdir(parents=True, exist_ok=True)
                new_pair(pair, Path(locations['sdk']), Path(locations['license']), BASE_PROFILE,
                         '127.0.0.1', 'localhost', port, approved_profile=json.dumps(capture_profile).encode())
            from proxy.collection_profile import collection_symbols
            verify_manifest(pair)
            if (network.settings(pair)['port'] != port
                    or collection_symbols(_load(pair/'proxy.json')['channel']['profile']) != frozenset(codes)):
                raise ValueError('证券范围或端口与已有采集配对不同，请选择新的配对目录')
            _save(self.collection_config, values)
        self.job('正在保存独立的采集部署…', save, lambda _: self.refresh_collection())

    def install_collection(self):
        self.require()
        cfg = collection.settings(self.collection_config)
        target = model_path(self.qmt, cfg['model'])
        existing = digest(_existing(target))
        if existing is None:
            raise ValueError(f'请先在 QMT 创建并编译「{cfg["model"]}」模型')
        if cfg['model'].casefold() == self.model.casefold() or not messagebox.askokcancel(
                '安装采集 Agent', f'请先停止该采集模型并关闭编辑器。安装到 {target}？', parent=self.root):
            return
        self.job('正在安装只读采集模型…', lambda: install_agent(cfg['pair'], self.qmt, cfg['model'], existing),
                 lambda result: self.notice.set(result[0]))

    def collection_power(self, start):
        cfg = collection.settings(self.collection_config)
        runtime = ProxyRuntime(cfg['pair'])
        if not start and not messagebox.askokcancel('停止采集 Proxy', '停止后采集与盘后补数将断开。', parent=self.root):
            return
        self.job('正在启动采集 Proxy…' if start else '正在停止采集 Proxy…',
                 runtime.start if start else runtime.stop, lambda _: self.refresh_collection())

    def start_collection(self):
        cfg = collection.settings(self.collection_config)
        if ProxyRuntime(cfg['pair']).status()['state'] != 'ready':
            raise ValueError('请先启动采集 Proxy')
        if self.collection_process is not None and self.collection_process.poll() is None:
            raise ValueError('行情采集控制台已经打开')
        python = Path(sys.executable).with_name('python.exe')
        self.collection_process = subprocess.Popen(
            [str(python), '-I', '-B', str(ADAPTER/'qmt_proxy.py'), 'collection', 'run',
             '--settings', str(self.collection_config)], cwd=ROOT, creationflags=subprocess.CREATE_NEW_CONSOLE)

    def reload(self):
        self.restart_generation = None
        self.network_restart.pack_forget()
        if self.account_form is not None:
            self.account_form.frame.destroy()
            self.account_form = None
        had_runtime = self.runtime is not None
        if self.form is not None:
            self.form.frame.destroy()
            self.form = None
        self.runtime = None
        self.shell.pack_forget()
        self.record = self.db.default()
        if self.record is None:
            rows = self.db.migration_rows()
            if len(rows) == 1:
                pair, qmt, model = rows[0]
                try:
                    self.db.activate(pair, qmt, model, '', '', 0)
                except (OSError, ValueError) as exc:
                    self.notice.set(f'旧配对核验失败：{exc}')
                else:
                    self.record = self.db.default()
            if self.record is None:
                self.open_form(legacy=rows)
                return
        self.pair = Path(self.record[0])
        try:
            if not self.db.matches(self.record[0], self.record[3]):
                raise ValueError('配对清单与登记时不同')
            verify_manifest(self.pair)
            self.qmt, self.model = Path(self.record[1]), self.record[2]
            self.agent_install_hint.set(f'首次安装：先在 QMT「模型研究」创建名为「{self.model}」的 Python 模型，'
                                       '保存并编译成功后关闭编辑器，再点击下方「安装 / 更新 QMT Agent」。'
                                       '\n更新已编译的模型：先停止模型并关闭编辑器，再更新。')
            self.config = summary(self.pair)
            self.first_seen = self.db.first_handshake(self.config['route_id'])
            self.runtime = ProxyRuntime(self.pair)
            for label, path in zip(self.agent_paths, (self.qmt, self.qmt/'python'/(self.model+'.py'), self.pair/'strategy.py')):
                label.configure(text=str(path))
            binding = self.active_profile().get('trade_binding') or {}
            account_id = binding.get('account_id', '')
            self.masked_account = '•••• ' + account_id[-4:] if len(account_id)>4 else ('••••' if account_id else '未绑定')
            self.account_number.configure(text=self.masked_account)
            self.account_environment.configure(text='本地仿真' if 'paper_broker' in self.active_profile() else {'live':'实盘','simulation':'仿真盘'}.get(self.config['environment'],'未绑定'))
            self.trade_reason.configure(text=self.config['trade_unavailable'])
            self.load_network_form()
            self.account_form = SettingsForm(self,self.locations(),self.active_profile(),account_panel=self.account_panel)
            self.account_form.frame.pack(fill='x',pady=(8,0))
        except (OSError, ValueError, KeyError) as exc:
            self.runtime = None
            self.open_form()
            self.notice.set(f'默认配对不可用，请恢复已有配对或重新初始化。{exc}')
            return
        self.shell.pack(fill='both',expand=True)
        self.show_page(bool(self.settings_page.winfo_manager()) and had_runtime)
        self.notice.set('')
        self.refresh()

    def active_profile(self):
        return json.loads((self.pair/'proxy.json').read_bytes())['channel']['profile']

    def locations(self):
        values = configuration.fields(self.work_root, self.record)
        if self.runtime:
            net = network.settings(self.pair)
            values.update({k:net[k] for k in ('listen','server','port')})
        return values

    def require(self):
        if self.runtime is None or self.db.default() != self.record or not self.db.matches(self.record[0], self.record[3]):
            raise ValueError('默认配置不可用或已变化，请重新打开管理器。')
        return self.runtime

    def refresh(self):
        try:
            if self.runtime and self.form is None:
                if self.db.default() != self.record or not self.db.matches(self.record[0], self.record[3]):
                    self.reload()
                else:
                    self.read_status()
        except Exception as exc:
            self.clear_status(f'读取实例状态失败　{exc}')
            self.projection = {}
            self.certificates.clear()
            self.clients.delete(*self.clients.get_children())

    def read_status(self):
        state = self.runtime.status()
        self.show_power(state)
        activity = read_activity(self.pair) or {}
        if (not state.get('pid') or not state.get('public_control')
                or activity.get('control_id') != state['public_control'] or activity.get('pid') != state['pid']
                or not 0 <= time.time()*1000-activity.get('published_at_ms',0) <= 15000):
            activity = {}
        self.projection = activity
        link = agent_link_state(state)
        if link == 'ready' and self.first_seen is None:
            self.first_seen = self.db.first_handshake(self.config['route_id'],int(time.time()*1000))
        recent = activity.get('last_success_ms',{})
        streams = sum(v.get('active_streams',0) for v in activity.get('clients',{}).values())
        state_names = {'ready': '运行中', 'starting': '启动中', 'stopping': '停止中', 'stopped': '已停止',
                       'faulted': '异常', 'closed': '已关闭', 'unknown': '待核实'}
        proxy_state = state['state']
        writable = trade_mode.current(self.pair, self.config['route_id'])
        old_proxy = state.get('pid') and state.get('trade_mode_scope') != 'instance'
        mode = '待核实' if old_proxy else ('读写' if writable else '只读')
        login = self.runtime.autostart_enabled()
        self.login_switch.state(['selected' if login else '!selected', 'disabled' if self.busy else '!disabled'])
        can_change = not old_proxy and (writable or not self.config['trade_unavailable'])
        self.write_switch.state(['selected' if writable and not old_proxy else '!selected',
                                 '!disabled' if can_change and not self.busy else 'disabled'])
        self.account_form.sync_live_mode()
        environment = {None: '未绑定账户', 'simulation': '仿真盘', 'live': '实盘'}.get(self.config.get('environment'), '未知')
        if self.config.get('local_paper'):
            environment = '本地仿真'
        cards = (
            ('WT 客户端', f'{streams} 个活动流' if activity else '暂无活动观测', 'Good' if streams else 'Neutral'),
            ('当前监听', state.get('endpoint') or '尚未监听', 'Neutral'),
            ('配对账户环境', environment, 'Alert' if environment == '实盘' else 'Neutral'),
            ('Proxy 服务', state_names.get(proxy_state, proxy_state),
             {'ready': 'Good', 'faulted': 'Alert'}.get(proxy_state, 'Neutral')),
            ('QMT Agent', AGENT_LINK_LABELS.get(link, '待确认握手'),
             {'ready': 'Good', 'faulted': 'Alert'}.get(link, 'Neutral')),
            ('交易模式', mode, 'Alert' if old_proxy or writable else 'Neutral'))
        for title, value, tone in cards:
            style = tone+'.Card.TLabel'
            if title in ('当前监听','配对账户环境','交易模式'):
                style = 'Live.Meta.TLabel' if tone=='Alert' else 'Meta.TLabel'
            self.status_cards[title].configure(text=value, style=style)
        net = network.settings(self.pair)
        self.diagnostics.configure(text='下次监听　'+identity.address(net['listen'],net['port'])+
            '　 客户端地址　'+identity.address(net['server'],net['port'])+
            '\n首次握手　'+(timestamp(self.first_seen) if self.first_seen else '待完成')+
            '　 登录自启　'+('已启用' if login else '未启用'))
        if proxy_state in ('faulted','unknown'):
            self.detail_note.configure(text=state.get('detail') or '请核对当前进程状态。')
            self.detail_note.pack(anchor='w')
        else:
            self.detail_note.pack_forget()
        self.trade_reason.configure(text=self.config['trade_unavailable'])
        captions = dict(MARKET, WatchTicks='行情推送',GetAccount='资金查询',ListPositions='持仓查询',
                        ListOrders='委托查询',ListFills='成交查询',WatchTradeReports='交易回报')
        activity_rows = {name: (captions.get(name,'业务调用'), name, timestamp(ms)) for name, ms in
                         sorted(recent.items(),key=lambda entry:entry[1],reverse=True)}
        if not activity_rows:
            activity_rows['__empty__'] = ('本次运行暂无成功调用', '—', '—')
        for item in set(self.activity.get_children()) - activity_rows.keys():
            self.activity.delete(item)
        for index,(item, values) in enumerate(activity_rows.items()):
            if self.activity.exists(item):
                self.activity.item(item, values=values)
                self.activity.move(item,'',index)
            else:
                self.activity.insert('', 'end', iid=item, values=values)
        selected = self.clients.selection()
        certs = identity.list_clients(self.pair)
        self.certificates = {c['fingerprint']:c for c in certs}
        self.clients.delete(*self.clients.get_children())
        for c in certs:
            active = activity.get('clients',{}).get(c['client_id'],{})
            rights = ['本机' if c['local'] else '行情/历史'] + list(c['bindings'])
            if c['download']: rights.append('补数')
            if c['revoked']: rights = ['已撤销']
            streams = active.get('active_streams',0)
            observed = f'{streams} 个活动流' if streams else timestamp(active.get('last_seen_ms'))
            expiry = c.get('expires_at') or ''
            if expiry:
                until = datetime.fromisoformat(expiry.replace('Z','+00:00')) - datetime.now(timezone.utc)
                due = '（已到期）' if until <= timedelta(0) else '（即将到期）' if until <= timedelta(days=30) else ''
                expiry = expiry[:10]+due
            self.clients.insert('', 'end', iid=c['fingerprint'], values=(c['client_id'],' / '.join(rights),expiry,observed))
        if selected and selected[0] in self.certificates:
            self.clients.selection_set(selected[0])
        self.client_details()

    def client_details(self, _event=None):
        selected = self.clients.selection()
        cert = self.certificates.get(selected[0]) if selected else None
        self.client_note.set(f'证书 SHA-256　{cert["fingerprint"]}' if cert else
                             '选中客户端可查看证书指纹。活动列显示当前进程观察到的流或最近 RPC 时间。')

    def show_power(self, state):
        phase = state['state']
        if self.restart_generation is not None and (phase != 'ready' or state.get('generation') != self.restart_generation):
            self.restart_generation = None
            self.network_restart.pack_forget()
        if phase == 'faulted':
            action = 'stop' if state.get('pid') else 'start'
        else:
            action = {'ready': 'stop', 'stopped': 'start'}.get(phase)
        self.power_action = action
        self.power.state(['selected' if state.get('pid') else '!selected'])
        labels = {'starting': '启动中…', 'stopping': '停止中…', 'closed': '停止中…'}
        text = {'start': '启动 Proxy', 'stop': '停止 Proxy'}.get(action, labels.get(phase, '正在核对状态…'))
        self.power.configure(text=text, state='normal' if action and not self.busy else 'disabled')

    def toggle_power(self):
        rt = self.require()
        requested = self.power_action
        self.show_power(rt.status())
        if not requested or self.power_action != requested:
            return
        if requested == 'start':
            self.power.configure(text='启动中…')
            self.job('正在启动 Proxy…', rt.start, self.runtime_done)
            return
        if self.confirm_disconnect('停止 Proxy', f'停止实例 {self.pair.name}？'):
            self.power.configure(text='停止中…')
            self.job('正在停止 Proxy…', rt.stop, self.runtime_done)

    def confirm_disconnect(self, title, question):
        count = sum(v.get('active_streams', 0) for v in self.projection.get('clients', {}).values())
        return messagebox.askyesno(title, f'{question}\n当前观察到 {count} 个活动流。已连接的客户端将断开。',
                                   parent=self.root, default=messagebox.NO)

    def runtime_done(self, state):
        self.notice.set('')  # 启停回执可能仍是过渡状态，首页按当前进程状态刷新。

    def network_saved(self, rt):
        self.load_network_form()
        self.notice.set('网络设置已保存，将在下次启动时生效。')
        self.refresh()
        if self.runtime is rt:
            state = rt.status()
            if state.get('pid') and state['state'] == 'ready':
                self.restart_generation = state['generation']
                self.network_restart.pack(side='left',padx=4)

    def apply_network_restart(self):
        rt = self.require()
        state = rt.status()
        if not state.get('pid') or state['state'] != 'ready' or state.get('generation') != self.restart_generation:
            self.network_restart.pack_forget()
            self.refresh()
            return
        if self.confirm_disconnect('重启 Proxy', '立即重启并应用已保存的网络设置？'):
            self.job('正在重启并应用网络设置…',rt.restart,self.runtime_done)

    def edit_trade_mode(self):
        rt = self.require()
        pair, route = self.pair, self.config['route_id']
        state = rt.status()
        if state.get('pid') and state.get('trade_mode_scope') != 'instance':
            raise ValueError('请先等当前 Proxy 就绪。旧版本 Proxy 需停止后用新版启动。')
        current = trade_mode.current(pair, route)
        if current != self.write_switch.instate(['selected']):
            self.refresh()
            return
        if not current and self.config['trade_unavailable']:
            raise ValueError(self.config['trade_unavailable'])
        mode = '只读' if current else '读写'
        effect = ('新的下单和撤单请求将被拒绝，已受理的命令继续核对。' if current else
                  '所有已获该账户访问权限的客户端都能提交下单和撤单请求。')
        if not current:
            clients = identity.list_clients(pair)
            now = datetime.now(timezone.utc)
            authorized = [c['client_id'] for c in clients if not c['revoked']
                          and self.config['binding'] in c['bindings'] and datetime.fromisoformat(c['expires_at']) > now]
            effect += '\n账户：' + self.account_environment.cget('text') + ' ' + self.masked_account
            effect += '\n获账户授权的客户端：' + ('、'.join(authorized) or '无')
        if messagebox.askyesno('切换实例交易模式', f'将 {pair.name} 切换为「{mode}」？\n{effect}',
                               parent=self.root, default=messagebox.NO):
            self.job('正在保存交易模式…', lambda: trade_mode.change(pair, route, current, not current),
                     lambda _: self.notice.set(f'实例交易模式已切换为{mode}'))

    def build_network_page(self, page):
        self.network_values = network_fields(page,self,{})
        ttk.Label(page, wraplength=620, justify='left', text='改动在下次启动时生效。保存后可以立即重启。'
                  '如果客户端访问地址发生变化，请同步更新 WT 的连接配置。').grid(
                      row=4, columnspan=2, sticky='w', pady=10)
        actions = ttk.Frame(page)
        actions.grid(row=5, columnspan=2, sticky='w')
        self.network_save = ttk.Button(actions, text='保存网络设置', style='Primary.TButton',
                                      command=self.command('网络设置', self.save_network_form))
        self.network_save.pack(side='left')
        self._button(actions, '重新读取', self.load_network_form)
        self.network_restart = ttk.Button(actions,text='立即重启以应用',command=self.command('重启 Proxy', self.apply_network_restart))

    def load_network_form(self):
        self.network_revision = None
        self.network_save.state(['disabled'])
        if self.runtime is None:
            return
        settings = network.settings(self.pair)
        for key,var in self.network_values.items():
            var.set(str(settings[key]))
        self.network_revision = network.revision(settings)
        self.network_save.state(['!disabled'])

    def save_network_form(self):
        rt = self.require()
        pair, revision = self.pair, self.network_revision
        if revision is None:
            return
        listen = self.network_values['listen'].get().strip()
        server = self.network_values['server'].get().strip()
        port = int(self.network_values['port'].get().strip())
        self.job('正在核验并保存网络配置…', lambda: network.save_settings(pair,listen,server,port,revision),
                 lambda _: self.network_saved(rt))

    def autostart(self):
        rt = self.require()
        current = rt.autostart_enabled()
        if current != self.login_switch.instate(['selected']):
            self.refresh()
            return
        enabled = not current
        if messagebox.askyesno('登录自启',f'{"启用" if enabled else "停用"}当前 Windows 用户登录时启动此 Proxy？',parent=self.root):
            rt.set_autostart(enabled)
            self.refresh()

    def install(self):
        self.require()
        target = model_path(self.qmt,self.model)
        expected = digest(_existing(target))
        if expected is None:
            raise ValueError(f'请先在 QMT「模型研究」创建 Python 模型「{self.model}」，保存、编译并关闭编辑器，再安装 Agent。')
        wanted = json.loads((self.pair/'pair.json').read_bytes())['files']['strategy.py']
        if expected and expected != wanted and not messagebox.askyesno('更新 QMT 模型',
                f'将备份并替换下列模型。请确认同名模型已在 QMT 中编译成功，已停止运行并关闭编辑器。\n\n{target}',parent=self.root):
            return
        pair,qmt,model = self.pair,self.qmt,self.model
        self.job('正在核对配对并安装 Agent…',lambda:install_agent(pair,qmt,model,expected),
                 lambda result:self.notice.set(result[0] + (f'。原文件备份　{result[1]}' if result[1] else '')))

    def check_install(self):
        self.require()
        pair, target = self.pair, model_path(self.qmt, self.model)
        def check():
            from proxy.manifest import verify_manifest
            verify_manifest(pair)
            wanted = json.loads((pair/'pair.json').read_bytes())['files']['strategy.py']
            current = digest(_existing(target))
            return '模型文件与配对一致' if current == wanted else '未安装' if current is None else '模型文件与配对不同'
        self.job('正在核验模型文件…', check, self.notice.set)

    def model_settings(self):
        self.require()
        self.open_form()

    def dialog(self, title):
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title(title)
        win.transient(self.root)
        body = ttk.Frame(win,padding=16)
        body.pack(fill='both',expand=True)
        body.columnconfigure(1,weight=1)
        return win,body

    def field(self, parent, row, label, value='', browse=None):
        var = tk.StringVar(value=value)
        ttk.Label(parent,text=label).grid(row=row,column=0,sticky='w',padx=(0,8),pady=4)
        ttk.Entry(parent,textvariable=var,width=52).grid(row=row,column=1,sticky='ew')
        if browse:
            def pick():
                choice = browse(parent=parent.winfo_toplevel(),title=label)
                if choice: var.set(choice)
            ttk.Button(parent,text='选择…',command=pick).grid(row=row,column=2,padx=(4,0))
        return var

    def open_form(self, profile=None, legacy=()):
        if self.form is not None:
            return
        self.form = SettingsForm(self, self.locations(), profile, legacy)
        self.shell.pack_forget()
        self.form.frame.pack(fill='both', expand=True)
        if not self.form.reuse:
            self.notice.set('核对各页配置后完成初始化。' if not self.runtime else '修改后点击保存生效。')

    def import_settings(self):
        self.open_form()
        self.form.import_file()

    def export_settings(self):
        self.require()
        output = filedialog.asksaveasfilename(parent=self.root, title='导出部署配置（隐藏资金账号）',
                    defaultextension='.json', initialfile='qmt-manager-settings.json', filetypes=[('JSON','*.json')])
        if output:
            profile = self.active_profile()
            if 'paper_broker' in profile:
                from proxy.paper_ledger import read_state
                _, profile['paper_broker'] = read_state(self.pair, profile['paper_broker'])
            configuration.export_file(Path(output), self.locations(), profile)
            self.notice.set('已导出部署配置。账号、证书和密钥留在本机。')

    def selected_cert(self):
        self.require()
        selected = self.clients.selection()
        if not selected or selected[0] not in self.certificates: raise ValueError('请先选择客户端证书')
        return self.certificates[selected[0]]

    def issue(self, rotate):
        self.require()
        selected = self.selected_cert() if rotate else None
        if selected and selected['local']: raise ValueError('请为远程 WT 登记独立身份')
        win,f = self.dialog('轮换客户端证书' if rotate else '签发客户端证书')
        csr = self.field(f,0,'客户端签名请求（CSR）','',filedialog.askopenfilename)
        out = self.field(f,1,'导出公有证书','',filedialog.asksaveasfilename)
        allowed = self.config.get('binding')
        binding = tk.StringVar(value=selected['bindings'][0] if selected and selected['bindings'] else '')
        ttk.Label(f,text='授权访问的账户绑定').grid(row=2,column=0,sticky='w')
        ttk.Combobox(f,textvariable=binding,values=('',allowed) if allowed else ('',),
                     state='readonly').grid(row=2,column=1,sticky='ew')
        download = tk.BooleanVar(value=bool(selected and selected['download']))
        ttk.Checkbutton(f,text='允许历史补数',variable=download,
                        state='normal' if 'PrepareHistory' in self.config['operations'] else 'disabled').grid(row=3,column=1,sticky='w')
        ttk.Label(f,text='账户绑定客户端共用本实例的交易模式。').grid(row=4,column=1,sticky='w')
        if rotate:
            ttk.Label(f,text='请使用 WT 在新私有目录沿用原客户端 ID 生成的 CSR。轮换后旧证书立即失效。',
                      wraplength=440).grid(row=5,column=0,columnspan=3,sticky='w')
        def submit():
            from cryptography import x509
            try:
                request,dest = Path(csr.get()),Path(out.get())
                raw = request.read_bytes()
                ident = identity.csr_id(x509.load_pem_x509_csr(raw))
                if selected and selected['client_id'] != ident: raise ValueError('签名请求与选中客户端不匹配')
                if selected and selected.get('revoked'):
                    raise ValueError('该证书已撤销。请在 WT 初始化新的客户端身份后重新签发')
                if not dest.is_absolute(): raise ValueError('请选择公有证书输出文件')
                rights = dict(expected_csr_sha256=digest(raw), download=download.get(),binding=binding.get().strip() or None,rotate=rotate,
                              expected_fingerprint=selected['fingerprint'] if selected else None)
                if not messagebox.askyesno('确认授权',f'实例 {self.pair.name}\n客户端 {ident}\n账户绑定 {rights["binding"] or "无"}\n'
                                           f'补数 {rights["download"]}　账户交易权限随实例模式生效',parent=win): return
                pair = self.pair
                win.destroy()
                self.job('正在写入证书登记…',lambda:identity.issue(pair,request,dest,**rights),
                         lambda _: (self.notice.set(f'已导出　{dest}。请在 WT 的新身份目录用 client-activate 激活证书，切换客户端配置并重连。'
                                                    if rotate else f'已导出　{dest}'),self.refresh()))
            except Exception as exc:
                messagebox.showerror('证书授权',str(exc),parent=win if win.winfo_exists() else self.root)
        ttk.Button(f,text='核对授权',command=submit).grid(row=6,column=1,sticky='e')
        appearance.show_dialog(win,self.root)

    def revoke(self):
        cert = self.selected_cert()
        if cert['local']: raise ValueError('配对内置证书由本实例持有；请选择已登记的远程客户端证书')
        if messagebox.askyesno('撤销证书',f'撤销此实例上客户端 {cert["client_id"]} 的证书？',parent=self.root):
            identity.revoke(self.pair,cert['client_id'],cert['fingerprint'])
            self.refresh()

    def audit(self):
        self.require()
        win,f = self.dialog('客户端授权记录')
        entries = tk.Text(f,width=95,height=18,wrap='word')
        entries.pack(fill='both',expand=True)
        before = None
        def more():
            nonlocal before
            rows = identity.audit_events(self.pair,before=before)
            entries.configure(state='normal')
            for row in rows:
                entries.insert('end',f'{row["at"]}　{row["action"]}　{row["actor"]}\n{row["client_id"]}　'
                               f'账户 {row["bindings"]}　补数 {row["download"]}\n\n')
            if rows: before = rows[-1]['id']
            else: button.configure(state='disabled')
            entries.configure(state='disabled')
        button = ttk.Button(f,text='更早记录',command=more)
        button.pack(anchor='e')
        more()
        appearance.show_dialog(win,self.root)
