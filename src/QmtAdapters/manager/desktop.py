"""QMT 登录会话中的本机桌面。证书、权限、配对和服务控制沿用各自的正式后端。"""
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path
from queue import Empty, Queue
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from proxy import identity
from proxy.activity import read_activity
from .install import digest, install_agent, model_path, _existing
from . import network
from .runtime import ProxyRuntime
from .setup import ADAPTER, BASE_PROFILE, ROOT, Instances, new_pair, summary


def timestamp(ms):
    return datetime.fromtimestamp(ms / 1000).strftime('%Y-%m-%d %H:%M:%S') if ms else '尚无记录'


class Manager:
    def __init__(self, root):
        self.root = root
        root.title('QMT Proxy 管理器')
        root.geometry('950x675')
        root.minsize(790, 585)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.db = Instances(Path(os.environ.get('LOCALAPPDATA') or Path.home())/'Guanheng'/'QmtProxyManager')
        self.events = Queue()
        self.busy = False
        self.rows = {}
        self.certificates = {}
        self.runtime = None
        self.projection = {}
        self.config = {}
        self.current = tk.StringVar()
        self.notice = tk.StringVar(value='请选择已有配对，或新建实例。')
        main = ttk.Frame(root, padding=16)
        main.pack(fill='both', expand=True)
        bar = ttk.Frame(main)
        bar.pack(fill='x', pady=(0,12))
        ttk.Label(bar, text='实例').pack(side='left', padx=(0,8))
        self.selector = ttk.Combobox(bar, state='readonly', textvariable=self.current)
        self.selector.pack(side='left', fill='x', expand=True)
        self.selector.bind('<<ComboboxSelected>>', self.select)
        self._button(bar, '登记已有配对', lambda: self.wizard(True))
        self._button(bar, '新建实例', lambda: self.wizard(False))
        self.tabs = ttk.Notebook(main)
        self.tabs.pack(fill='both', expand=True)
        overview, agent, clients = [ttk.Frame(self.tabs, padding=18) for _ in range(3)]
        for page, name in zip((overview, agent, clients), ('运行状态','QMT Agent','客户端与权限')):
            self.tabs.add(page, text=name)
        self.overview = tk.StringVar()
        ttk.Label(overview, textvariable=self.overview, justify='left', wraplength=830).pack(anchor='w')
        actions = ttk.Frame(overview)
        actions.pack(anchor='w', pady=16)
        for label, action in [('启动 Proxy',self.start),('停止 Proxy',self.stop),('重启 Proxy',self.restart),
                              ('网络设置', self.network_settings),('刷新',self.refresh),
                              ('登录自启',self.autostart)]:
            self._button(actions, label, action)
        self.agent_label = tk.StringVar()
        ttk.Label(agent,textvariable=self.agent_label,wraplength=810,justify='left').pack(anchor='w')
        actions = ttk.Frame(agent)
        actions.pack(anchor='w', pady=16)
        self._button(actions, '安装 / 更新 QMT Agent', self.install)
        self._button(actions, '更改模型位置', self.model_settings)
        self._button(actions, '核验已安装文件', self.check_install)
        ttk.Label(agent, wraplength=800, text='安装后在 QMT「模型研究」打开同名模型，选择终端内置 Python 并点击「运行」。'
                  '如果列表中没有该名称，先在 QMT 新建同名 Python 模型，保存并关闭编辑器，再安装一次。').pack(anchor='w')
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
        ttk.Separator(main).pack(fill='x',pady=(12,5))
        ttk.Label(main,textvariable=self.notice,wraplength=870).pack(anchor='w')
        self.reload()
        root.after(120,self.poll)
        root.after(3000,self.tick)

    def close(self):
        if self.busy:
            self.notice.set('本机管理操作正在执行，完成后可关闭窗口。')
        else:
            self.root.destroy()

    def _button(self, parent, label, fn):
        def call():
            if self.busy:
                return
            try:
                fn()
            except Exception as exc:
                messagebox.showerror(label,str(exc),parent=self.root)
        ttk.Button(parent,text=label,command=call).pack(side='left',padx=(4,0))

    def job(self, text, work, done):
        self.busy = True
        self.selector.configure(state='disabled')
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
            self.selector.configure(state='readonly')
            if error is not None:
                self.notice.set(error)
                messagebox.showerror('操作失败',error,parent=self.root)
            else:
                try:
                    done(result)
                except Exception as exc:
                    self.notice.set(str(exc))
        self.root.after(120,self.poll)

    def tick(self):
        if not self.busy:
            self.refresh()
        self.root.after(3000,self.tick)

    def reload(self, pair=None):
        self.rows = {p:(Path(q),m) for p,q,m in self.db.rows()}
        self.selector['values'] = list(self.rows)
        self.current.set(os.path.normcase(str(pair)) if pair else next(iter(self.rows),''))
        self.select()

    def select(self, _event=None):
        self.runtime = None
        self.config = {}
        self.certificates.clear()
        self.clients.delete(*self.clients.get_children())
        self.client_note.set('')
        self.projection = {}
        self.agent_label.set('')
        self.overview.set('尚未选择实例')
        if self.current.get() not in self.rows:
            return
        try:
            self.pair = Path(self.current.get())
            self.qmt,self.model = self.rows[self.current.get()]
            self.config = summary(self.pair)
            self.first_seen = self.db.first_handshake(self.config['route_id'])
            self.runtime = ProxyRuntime(self.pair)
            self.agent_label.set(f'QMT 安装目录　{self.qmt}\n模型文件　{self.qmt / "python" / (self.model+".py")}\n'
                                 f'脚本来源　{self.pair / "strategy.py"}')
            self.notice.set('已选择实例')
            self.refresh()
        except (OSError, ValueError, KeyError) as exc:
            self.notice.set(str(exc))

    def require(self):
        if self.runtime is None:
            raise ValueError('请先登记并选择有效的配对目录')
        return self.runtime

    def refresh(self):
        if not self.runtime:
            return
        try:
            self.read_status()
        except Exception as exc:
            self.overview.set(f'读取实例状态失败　{exc}')
            self.projection = {}
            self.certificates.clear()
            self.clients.delete(*self.clients.get_children())

    def read_status(self):
        state = self.runtime.status()
        activity = read_activity(self.pair) or {}
        if (not state.get('pid') or not state.get('public_control')
                or activity.get('control_id') != state['public_control'] or activity.get('pid') != state['pid']
                or not 0 <= time.time()*1000-activity.get('published_at_ms',0) <= 15000):
            activity = {}
        self.projection = activity
        rows = state.get('components') or {}
        component = rows.get('qmt_agent_link', {})
        link = component.get('state') if isinstance(component,dict) else component
        if link == 'ready' and self.first_seen is None:
            self.first_seen = self.db.first_handshake(self.config['route_id'],int(time.time()*1000))
        role = {'ready':'已握手','starting':'等待握手','faulted':'连接中断','closed':'已关闭'}
        recent = activity.get('last_success_ms',{})
        last_ok = '\n'.join(f'    {name}　{timestamp(ms)}' for name,ms in sorted(recent.items())) or '    尚无当前进程的成功记录'
        pending = network.settings(self.pair)
        next_endpoint = identity.address(pending['listen'], pending['port'])
        self.overview.set(f'Proxy　{state["state"]}　{state.get("detail","")}\n'
                          f'当前监听　{state.get("endpoint") or "尚无监听回执"}\n'
                          f'下次启动监听　{next_endpoint}　　客户端地址　{identity.address(pending["server"],pending["port"])}\n'
                          f'QMT Agent　{role.get(link,"尚无当前握手证据")}\n'
                          f'首次握手验收　{timestamp(self.first_seen) if self.first_seen else "待完成"}\n'
                          f'配对写入权限　{"允许" if self.config["writes"] else "只读"}\n'
                          f'登录自启　{"已启用" if self.runtime.autostart_enabled() else "未启用"}\n\n'
                          f'最近成功的业务调用（本机时间）\n{last_ok}')
        selected = self.clients.selection()
        certs = identity.list_clients(self.pair)
        self.certificates = {c['fingerprint']:c for c in certs}
        self.clients.delete(*self.clients.get_children())
        for c in certs:
            active = activity.get('clients',{}).get(c['client_id'],{})
            rights = ['本机' if c['local'] else '行情/历史'] + list(c['bindings'])
            if c['download']: rights.append('补数')
            if c['writes_enabled']: rights.append('交易写入')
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

    def start(self):
        rt = self.require()
        self.job('正在启动 Proxy…',rt.start,self.runtime_done)

    def runtime_done(self, state):
        self.notice.set(state.get('detail') or state['state'])
        self.refresh()

    def stop(self):
        rt = self.require()
        n = sum(v.get('active_streams',0) for v in self.projection.get('clients',{}).values())
        if messagebox.askyesno('停止当前实例', f'停止 {self.pair.name}？当前观察到 {n} 个活动流。该实例的客户端将断开。'):
            self.job('正在关闭 Proxy…',rt.stop,self.runtime_done)

    def restart(self):
        rt = self.require()
        count = sum(v.get('active_streams',0) for v in self.projection.get('clients',{}).values())
        if messagebox.askyesno('重启当前实例', f'重启 {self.pair.name} 并应用已保存的网络配置？当前观察到 {count} 个活动流。客户端需要重连。'):
            self.job('正在等待原进程退出并重新启动…',rt.restart,self.runtime_done)

    def network_settings(self):
        self.require()
        pair = self.pair
        original = network.settings(pair)
        win,f = self.dialog('实例网络设置')
        listen = self.field(f,0,'监听地址',original['listen'])
        server = self.field(f,1,'客户端访问的 DNS 名或 IP',original['server'])
        port = self.field(f,2,'端口',str(original['port']))
        ttk.Label(f,wraplength=560,text='保存后重启 Proxy 生效。客户端连接目标变更时须同步更新 SDK 配置。'
                  '新的名称超出原证书覆盖范围时，管理器用当前实例 CA 更新服务端证书。').grid(row=3,columnspan=3,pady=8)
        def submit():
            try:
                changes = listen.get().strip(),server.get().strip(),int(port.get())
                endpoint = identity.address(changes[1], changes[2])
                if not messagebox.askyesno('确认网络设置',f'保存新配置？重启后客户端访问 {endpoint}。',parent=win):
                    return
                win.destroy()
                self.job('正在核验并保存网络配置…',
                         lambda:network.save_settings(pair,*changes,network.revision(original)),
                         lambda _: (self.notice.set('已保存，重启本实例后生效'),self.refresh()))
            except ValueError as exc:
                messagebox.showerror('网络设置',str(exc),parent=self.root)
        ttk.Button(f,text='保存下次启动配置',command=submit).grid(row=4,column=1,sticky='e')

    def autostart(self):
        rt = self.require()
        enabled = not rt.autostart_enabled()
        if messagebox.askyesno('登录自启',f'{"启用" if enabled else "停用"}当前 Windows 用户登录时启动此 Proxy？'):
            rt.set_autostart(enabled)
            self.refresh()

    def install(self):
        self.require()
        target = model_path(self.qmt,self.model)
        expected = digest(_existing(target))
        wanted = json.loads((self.pair/'pair.json').read_bytes())['files']['strategy.py']
        if expected and expected != wanted and not messagebox.askyesno('更新 QMT 模型',
                f'将备份并替换下列模型。请确认它是本实例的专用模型，已停止并关闭编辑器。\n\n{target}'):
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
        self.wizard(True, existing=self.pair)

    def dialog(self, title):
        win = tk.Toplevel(self.root)
        win.title(title)
        win.transient(self.root)
        win.grab_set()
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

    def wizard(self, reuse, existing=None):
        win,f = self.dialog('登记已有实例' if reuse else '新建配对实例')
        folder,file = filedialog.askdirectory,filedialog.askopenfilename
        default_pair = ROOT / 'pair'
        initial_path = (existing or '') if reuse else default_pair
        pair = self.field(f,0,'已有配对目录' if reuse else '新配对输出路径',str(initial_path),folder if reuse else None)
        if not reuse:
            def pick_parent():
                parent = folder(parent=win,title='选择实例数据父目录')
                if parent: pair.set(str(Path(parent) / default_pair.name))
            ttk.Button(f,text='选择父目录…',command=pick_parent).grid(row=0,column=2)
        qmt = self.field(f,1,'QMT 安装根目录',str(self.qmt) if existing else '',folder)
        model = self.field(f,2,'QMT 模型名称',self.model if existing else 'WT_QMT_PROXY')
        if not reuse:
            sdk = self.field(f,3,'QMT 配套 pythonw.exe','',file)
            qmt.trace_add('write',lambda *_:sdk.set(str(Path(qmt.get())/'bin.x64'/'pythonw.exe')))
            lic = self.field(f,4,'CPython 3.6.8 许可证',str(ADAPTER/'distribution/CPYTHON-3.6.8-LICENSE.txt'),file)
            profile = self.field(f,5,'能力配置 JSON',str(BASE_PROFILE),file)
            listen = self.field(f,6,'监听地址','127.0.0.1')
            name = self.field(f,7,'证书 DNS 名或 IP','localhost')
            port = self.field(f,8,'端口','18443')
            account = self.field(f,9,'附加只读账户（可留空）')
            env = tk.StringVar(value='simulation')
            ttk.Label(f,text='只读账户环境').grid(row=10,column=0,sticky='w')
            ttk.Combobox(f,textvariable=env,state='readonly',values=('simulation','live')).grid(row=10,column=1,sticky='w')
            ttk.Label(f,wraplength=600,text='默认配置用于只读行情和历史。账户或交易实例使用已核实的私有能力配置。'
                      '重新配对会生成新的 CA、客户端和 Agent，原实例保留。').grid(row=11,columnspan=3,sticky='w',pady=6)
        def submit():
            try:
                path,root = Path(pair.get().strip()), Path(qmt.get().strip())
                title = model.get().strip()
                if not path.is_absolute(): raise ValueError('请填写绝对配对路径')
                model_path(root,title)
                if not reuse:
                    args = (path,Path(sdk.get()),Path(lic.get()),Path(profile.get()),listen.get(),name.get(),int(port.get()),account.get().strip(),env.get())
                    approved_profile = args[3].read_bytes()
                    enabled = json.loads(approved_profile).get('writes_enabled',False)
                    if enabled and not messagebox.askyesno('核实交易权限','此配置允许交易写入，确定生成该权限的配对？',parent=win):
                        return
                def prepare():
                    if not reuse: new_pair(*args, approved_profile=approved_profile)
                    self.db.save(path,root,title)
                    return path.resolve()
                win.destroy()
                def registered(result):
                    self.reload(result)
                    self.tabs.select(1)
                    self.notice.set('配对已核验。请安装模型、启动 Proxy，并在 QMT 运行模型；首次握手后完成验收。')
                self.job('正在核验已有配对…' if reuse else '正在采集 SDK、生成并核验新配对…',prepare,registered)
            except Exception as exc:
                messagebox.showerror('实例配置',str(exc),parent=win)
        ttk.Button(f,text='登记实例' if reuse else '采集并生成配对',command=submit).grid(row=12,columnspan=3,sticky='e',pady=8)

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
        ttk.Label(f,text='授权读取的账户绑定').grid(row=2,column=0,sticky='w')
        ttk.Combobox(f,textvariable=binding,values=('',allowed) if allowed else ('',),
                     state='readonly').grid(row=2,column=1,sticky='ew')
        download,writes = tk.BooleanVar(value=bool(selected and selected['download'])),tk.BooleanVar(value=bool(selected and selected['writes_enabled']))
        ttk.Checkbutton(f,text='允许历史补数',variable=download,
                        state='normal' if 'PrepareHistory' in self.config['operations'] else 'disabled').grid(row=3,column=1,sticky='w')
        ttk.Checkbutton(f,text='允许交易写入',variable=writes,
                        state='normal' if self.config['writes'] else 'disabled').grid(row=4,column=1,sticky='w')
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
                rights = dict(expected_csr_sha256=digest(raw), download=download.get(),binding=binding.get().strip() or None,writes=writes.get(),rotate=rotate,
                              expected_fingerprint=selected['fingerprint'] if selected else None)
                if not messagebox.askyesno('确认授权',f'实例 {self.pair.name}\n客户端 {ident}\n账户绑定 {rights["binding"] or "无"}\n'
                                           f'补数 {rights["download"]}　交易写入 {rights["writes"]}',parent=win): return
                pair = self.pair
                win.destroy()
                self.job('正在写入证书登记…',lambda:identity.issue(pair,request,dest,**rights),
                         lambda _: (self.notice.set(f'已导出　{dest}'),self.refresh()))
            except Exception as exc:
                messagebox.showerror('证书授权',str(exc),parent=self.root)
        ttk.Button(f,text='核对授权',command=submit).grid(row=5,column=1,sticky='e')

    def revoke(self):
        cert = self.selected_cert()
        if cert['local']: raise ValueError('配对内置证书由本实例持有；请选择已登记的远程客户端证书')
        if messagebox.askyesno('撤销证书',f'撤销此实例上客户端 {cert["client_id"]} 的证书？'):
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
                               f'账户 {row["bindings"]}　补数 {row["download"]}　写入 {row["writes_enabled"]}\n\n')
            if rows: before = rows[-1]['id']
            else: button.configure(state='disabled')
            entries.configure(state='disabled')
        button = ttk.Button(f,text='更早记录',command=more)
        button.pack(anchor='e')
        more()
