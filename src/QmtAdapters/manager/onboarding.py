"""初始化、恢复与部署配置编辑。界面只修改草稿，通过核验后切换默认登记。"""
from hashlib import sha256
import json
import sqlite3
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import appearance, configuration as cfg, network
from .capabilities import CapabilityEditor
from .install import model_path
from .runtime import ProxyRuntime
from .setup import BASE_PROFILE, new_pair, summary
from proxy.manifest import verify_manifest
from proxy import paper_ledger, trade_mode
from proxy.trade_mode import unavailable_reason


def next_pair(current):
    candidate = current.with_name(current.name + '-new')
    n = 1
    while candidate.exists():
        n += 1
        candidate = current.with_name(f'{current.name}-new-{n}')
    return candidate


def confirm(parent, title, lines):
    """显示可滚动的完整差异；只有用户明确应用才继续。"""
    win = tk.Toplevel(parent)
    win.withdraw()
    win.title(title)
    win.transient(parent)
    accepted = tk.BooleanVar(master=win, value=False)
    body = tk.Text(win, width=74, height=min(20, max(6,len(lines)+2)), wrap='word',font='TkDefaultFont',padx=10,pady=8)
    scrollbar = ttk.Scrollbar(win, command=body.yview)
    scrollbar.pack(side='right',fill='y')
    body.configure(yscrollcommand=scrollbar.set)
    body.insert('end','\n'.join(lines))
    body.configure(state='disabled')
    body.pack(fill='both',expand=True)
    actions = ttk.Frame(win, padding=6)
    actions.pack(fill='x')
    def accept():
        accepted.set(True)
        win.destroy()
    ttk.Button(actions,text='确认',command=accept).pack(side='right')
    ttk.Button(actions,text='取消',command=win.destroy).pack(side='right')
    appearance.show_dialog(win,parent)
    parent.wait_window(win)
    return accepted.get()


def network_fields(parent, manager, locations):
    """初始化和网络设置使用同样的字段、顺序和说明。"""
    parent.columnconfigure(1, weight=1)
    fields = {}
    for row,(key,label) in enumerate((('listen','监听地址'),('port','端口'),('server','客户端访问的 DNS 名或 IP'))):
        fields[key] = manager.field(parent,row,label,str(locations.get(key,'')))
    return fields


class SettingsForm:
    def __init__(self, manager, locations, profile, legacy=(), *, account_panel=None):
        self.manager = manager
        self.account_only = account_panel is not None
        self.frame = ttk.Frame(account_panel if account_panel is not None else manager.root, padding=0 if account_panel is not None else 12)
        self.saving_capabilities = profile is not None
        self.initial = locations
        self.original = manager.active_profile() if manager.runtime else json.loads(BASE_PROFILE.read_bytes())
        self.expected = manager.record[6] if manager.record else 0
        self.network_revision = network.revision(network.settings(manager.pair)) if manager.runtime else None
        self.imported_private = False
        self.account_required = False
        self.reuse = None
        self.legacy = {row[0]:row for row in legacy}
        if account_panel is None:
            cap = self.build_pages(manager)
        else:
            self.values = {'pair':tk.StringVar(self.frame,value=str(locations['pair']))}
            cap = ttk.Frame(self.frame)
            cap.pack(fill='x')
        self.editor = CapabilityEditor(cap, manager.switch_images)
        self.editor.load(profile if profile is not None else self.original)
        if self.account_only and 'paper_broker' in self.original:
            self.paper_generation, active = paper_ledger.read_state(manager.pair, self.original['paper_broker'])
            self.original = dict(self.original, paper_broker=active)
            self.saved_paper = manager.db.paper_defaults(manager.record[3], active)
            self.editor.load(dict(self.original, paper_broker=self.saved_paper))
        self.editor.source.configure(text='配置行情与账户能力')
        self.locked_fields = []  # 只恢复本次后台操作前可编辑的控件。
        self.write_target = None  # 确认范围由新配对路径、资金账户和账户环境共同确定。
        self.draft_write = tk.BooleanVar(self.frame,value=False)
        self.draft_switch = ttk.Checkbutton(cap,text='交易写入（新配对）',variable=self.draft_write,
                                            image=manager.switch_images,compound='left',style='TButton',
                                            command=self.update_save_hint)
        actions = ttk.Frame(self.frame)
        self.form_actions = actions
        actions.pack(fill='x',pady=6)
        self.impact = ttk.Label(actions,style='Muted.TLabel',wraplength=700)
        self.impact.pack(anchor='w',pady=(0,6))
        self.save_button = ttk.Button(actions,style='Primary.TButton',command=manager.command('保存配置',self.submit))
        self.save_button.pack(side='left',padx=(4,0))
        if self.account_only and 'paper_broker' in self.original:
            manager._button(actions,'重新初始化仿真账户',self.reset_paper)
        if manager.runtime and account_panel is None:
            manager._button(actions,'取消', manager.reload)
        if profile is not None and account_panel is None:
            self.book.select(cap)
        if not manager.runtime and not legacy and (Path(locations['pair'])/'pair.json').is_file():
            try:
                self.use_pair(Path(locations['pair']))
            except (OSError, ValueError, KeyError) as exc:
                self.editor.source.configure(text=f'配对核验失败：{exc}')

        self.choice = None
        if not manager.runtime:
            self.choice = ttk.Frame(self.frame, padding=(20,16))
            ttk.Label(self.choice,text='初始化',style='Header.TLabel').pack(anchor='w')

            ttk.Label(self.choice,text='选择配对方式',style='Section.TLabel').pack(anchor='w',pady=(12,8))
            self.choice_mode = tk.StringVar(value='reuse' if self.reuse or legacy else 'new')
            for value,label in [('new','创建新配对'),('reuse','沿用已有配对')]:
                ttk.Radiobutton(self.choice,text=label,variable=self.choice_mode,value=value,
                                padding=(16,12)).pack(fill='x', pady=3)
            footer = ttk.Frame(self.choice)
            footer.pack(side='bottom', fill='x', pady=8)
            manager._button(footer,'导入配置',self.import_file)
            ttk.Button(footer,text='下一步  →',style='Primary.TButton',
                       command=manager.command('选择配对',self.advance_choice)).pack(side='right')
            manager._button(actions,'返回选择',self.show_choice)
            self.show_choice()

        watched = (self.values['pair'], self.editor.account, self.editor.environment,
                   self.editor.backend, *self.editor.paper_values.values(), *self.editor.market.values(), *self.editor.periods.values())
        traces = [(var,var.trace_add('write', self.update_save_hint)) for var in watched]
        def release_traces(event):
            if event.widget == self.frame:
                for var,token in traces:
                    var.trace_remove('write',token)
        self.frame.bind('<Destroy>',release_traces,add='+')
        self.update_save_hint()

    def build_pages(self, manager):
        title = '部署配置' if manager.runtime else '初始化 QMT Proxy'
        top = ttk.Frame(self.frame)
        self.form_header = top
        top.pack(fill='x', pady=(0,8))
        ttk.Label(top, text=title, style='Section.TLabel').pack(side='left')
        manager._button(top, '导入配置…', self.import_file)
        if not manager.runtime:
            manager._button(top, '手动配置', self.manual)
            manager._button(top, '沿用已有配对…', self.pick_pair)
        self.legacy_chooser = ttk.Frame(self.frame)
        if len(self.legacy) > 1:
            self.legacy_chooser.pack(fill='x')
            ttk.Label(self.legacy_chooser, text='发现多套旧配对，请选定以后使用的默认配对。').pack(anchor='w')
            chooser = ttk.Combobox(self.legacy_chooser, state='readonly', values=list(self.legacy))
            chooser.pack(fill='x')
            chooser.bind('<<ComboboxSelected>>', lambda _:manager.command('沿用旧配对',lambda:self.use_pair(Path(chooser.get())))())
        self.book = ttk.Notebook(self.frame)
        self.book.pack(fill='both', expand=True)
        paths, cap, net = [ttk.Frame(self.book,padding=8) for _ in range(3)]
        for page,label in [(paths,'安装与模型'),(cap,'账户与能力'),(net,'网络设置')]:
            self.book.add(page,text=label)
            page.columnconfigure(1,weight=1)
        self.values = network_fields(net,manager,self.initial)
        for i,key in enumerate(('pair','qmt','model','sdk','license')):
            browse = {'qmt':filedialog.askdirectory,'sdk':filedialog.askopenfilename,'license':filedialog.askopenfilename}.get(key)
            self.values[key] = manager.field(paths,i,cfg.LABELS[key],str(self.initial[key]),browse)
        self.last_qmt = self.initial['qmt']
        self.values['qmt'].trace_add('write', self.qmt_changed)
        return cap

    def reset_paper(self):
        m = self.manager
        runtime = m.require()
        profile = self.editor.snapshot()
        if not self.paper_settings_only(profile):
            raise ValueError('重置只处理仿真账户，请先核对账户类型和行情配置')
        if runtime.status()['state'] not in ('stopped','faulted'):
            raise ValueError('请先停止策略和 Proxy，再重置仿真账户')
        requested = profile['paper_broker']
        if not messagebox.askokcancel('重新初始化仿真账户',
                f'请确认策略已停止。将归档旧账本，按 {requested["initial_cash"]} 元重新开始，持仓和挂单清零。'
                f'佣金万分之 {requested["commission_bps"]}，每单最低 {requested["minimum_fee"]} 元，'
                f'股票卖出税万分之 {requested["sell_tax_bps"]}。'
                '\nQMT Agent、客户端证书和交易写入开关沿用当前设置。',
                parent=self.frame, default=messagebox.CANCEL):
            return
        generation = self.paper_generation
        record = m.record
        def verify_selection():
            if m.db.default() != record or not m.db.matches(record[0],record[3]):
                raise ValueError('默认配对已变化，请刷新后重试')
        def work():
            return runtime.reset_paper_account(requested, generation, verify_selection)
        def done(archive):
            m.reload()
            m.notice.set('仿真账本已重置。' + (f'旧账本保存在 {archive}' if archive else '原账户尚未产生账本。'))
        m.job('正在重置仿真账本…',work,done)

    def paper_settings_only(self, profile):
        if not self.account_only or 'paper_broker' not in self.original or 'paper_broker' not in profile:
            return False
        # 同时修改了行情等能力时，仍走完整的新配对流程。
        return cfg.portable(self.initial,dict(profile,paper_broker=self.original['paper_broker'])) == cfg.portable(
            self.initial,self.original)

    def generates_pair(self, profile, target):
        if self.reuse is not None or self.paper_settings_only(profile):
            return False
        if not self.manager.runtime or target != self.manager.pair or self.imported_private:
            return True
        before = cfg.portable(self.initial,self.original)
        after = cfg.portable(self.initial,profile)
        old = self.original.get('trade_binding') or {}
        new = profile.get('trade_binding') or {}
        upgrade = self.saving_capabilities and (old.get('symbol_rules') or unavailable_reason(self.original))
        return (old.get('account_id') != new.get('account_id') or before != after
                or bool(upgrade and not unavailable_reason(profile)))

    def update_save_hint(self, *_):
        text, hint = '保存配置', ''
        generate = False
        scope = None
        try:
            if self.reuse is not None:
                text = '沿用配对并继续'
                hint = '继续使用已有的 Agent 和客户端证书。'
            else:
                profile = self.editor.snapshot()
                target = Path(self.values['pair'].get().strip())
                generate = self.generates_pair(profile,target)
                if self.paper_settings_only(profile):
                    text = '保存下次初始化参数'
                    hint = '当前账本沿用创建时的资金和费率。重新初始化将建立新的空账本。'
                if generate:
                    if not unavailable_reason(profile):
                        binding = profile['trade_binding']
                        scope = (target,binding['account_id'],binding['account_environment'])

                    text = '保存并生成新配对'
                    hint = '保存后请在「QMT Agent」安装 / 更新 QMT Agent，并在 WT 更换客户端凭据。'
                    if (self.original.get('trade_binding') or {}).get('symbol_rules') and not unavailable_reason(profile):
                        text = '解除旧证券限制并生成新配对'
                        hint += ' 启用交易写入后将按账户范围交易。'
        except ValueError:
            # 编辑中的不完整输入在保存时由原校验器指出。
            generate = True
        if scope != self.write_target:
            self.draft_write.set(False)
        self.write_target = scope
        if generate:
            self.draft_switch.pack(anchor='w',pady=4)
            self.draft_switch.state(['!disabled' if scope and not self.manager.busy else 'disabled'])
            mode = '读写' if self.draft_write.get() else '只读'
            hint = f'新配对交易模式：{mode}。' + hint
        else:
            self.draft_switch.pack_forget()
        self.editing_new_pair = generate
        self.sync_live_mode()
        self.save_button.configure(text=text)
        self.impact.configure(text=hint)

    def sync_live_mode(self):
        if self.account_only:
            live = self.manager.live_mode
            switch = self.manager.write_switch
            switch.configure(text='当前配对交易写入' if self.editing_new_pair else '交易写入')
            if self.editing_new_pair and not switch.instate(['selected']):
                live.pack_forget()
            elif not live.winfo_manager():
                if self.frame.winfo_manager():
                    live.pack(fill='x',before=self.frame)
                else:
                    live.pack(fill='x')

    def lock_fields(self, busy):
        if busy:
            stack = list(self.frame.winfo_children())
            while stack:
                widget = stack.pop()
                stack.extend(widget.winfo_children())
                if isinstance(widget,(ttk.Entry,ttk.Combobox,ttk.Checkbutton,ttk.Radiobutton,ttk.Button)) and widget.instate(['!disabled']):
                    widget.state(['disabled'])
                    self.locked_fields.append(widget)
        else:
            for widget in self.locked_fields:
                widget.state(['!disabled'])
            self.locked_fields.clear()
            self.update_save_hint()

    def show_choice(self):
        for widget in (self.form_header,self.legacy_chooser,self.book,self.form_actions):
            widget.pack_forget()
        self.choice.pack(fill='both',expand=True)

    def show_fields(self):
        if self.choice is None:
            return
        self.choice.pack_forget()
        self.form_header.pack(fill='x',pady=(0,8))
        if len(self.legacy)>1:
            self.legacy_chooser.pack(fill='x')
        self.form_actions.pack(side='bottom',fill='x',pady=6)
        self.book.pack(fill='both',expand=True)

    def advance_choice(self):
        if self.choice_mode.get() == 'new':
            self.manual()
        elif not self.reuse:
            if len(self.legacy) == 1:
                self.use_pair(Path(next(iter(self.legacy))))
            else:
                self.pick_pair()
                if not self.reuse:
                    return
        self.show_fields()

    def manual(self):
        self.reuse = None
        self.imported_private = False
        self.account_required = False
        for tab in (1,2):
            self.book.tab(tab,state='normal')
        self.editor.load()
        current = Path(self.values['pair'].get())
        if current.exists():
            self.values['pair'].set(str(next_pair(current)))
        self.manager.notice.set('填写配置后生成新的默认配对。')

    def qmt_changed(self, *_):
        sdk = self.values['sdk']
        if not sdk.get() or sdk.get() == str(Path(self.last_qmt)/'bin.x64/pythonw.exe'):
            sdk.set(str(Path(self.values['qmt'].get())/'bin.x64/pythonw.exe'))
        self.last_qmt = self.values['qmt'].get()

    def pick_pair(self):
        folder = filedialog.askdirectory(parent=self.frame,title='选择包含 pair.json 的配对目录')
        if folder:
            self.use_pair(Path(folder))

    def use_pair(self, path):
        verify_manifest(path)
        summary(path)
        net = network.settings(path)
        profile = json.loads((path/'proxy.json').read_bytes())['channel']['profile']
        row = self.legacy.get(str(path)) or self.legacy.get(str(path).lower())
        self.reuse_digest = sha256((path/'pair.json').read_bytes()).hexdigest()
        self.reuse = path
        self.imported_private = False
        self.account_required = False
        self.values['pair'].set(str(path))
        if row:
            self.values['qmt'].set(row[1])
            self.values['model'].set(row[2])
        self.editor.load(profile)
        self.book.tab(1, state='disabled')
        self.book.tab(2, state='disabled')
        self.book.select(0)
        for k in ('listen','server','port'):
            self.values[k].set(net[k])
        self.manager.notice.set('将沿用原配对、模型和证书。请核对 QMT 安装目录及模型名称。')

    def import_file(self):
        path = filedialog.askopenfilename(parent=self.frame,title='导入管理器部署配置',filetypes=[('JSON','*.json')])
        if not path:
            return
        raw = Path(path).read_text(encoding='utf-8-sig')
        private = json.loads(raw)
        is_private = isinstance(private, dict) and private.get('schema') == 'qmt.proxy-agent.v1'
        if is_private:
            from agent.account_currency import configured_account_currency
            from guanheng_qmt_shm_agent.trading_contract import validate_trade_binding
            if not isinstance(private.get('operations'), list) or not all(isinstance(op,str) for op in private['operations']):
                raise ValueError('私有能力配置的接口列表格式无效。')
            configured_account_currency(private)
            if private.get('trade_binding'):
                binding = validate_trade_binding(private['trade_binding'], allow_simulation=True)
                if 'symbol_rules' in binding:
                    raise ValueError('此私有配置包含旧证券限制，请沿用原配对或重新按账户配置。')
            data = cfg.portable(self.initial, private)
        else:
            data = cfg.parse(raw)
        before = cfg.portable(self.initial,self.original)
        lines = cfg.difference(before,data) or ['部署字段与当前配置相同。']
        if is_private:
            lines.append('导入私有 Agent 能力配置，保留当前部署路径。账户绑定及高级参数由所选文件提供。')
        if not confirm(self.manager.root,'导入配置到草稿',lines + ['导入后还可编辑，保存时才生效。']):
            return
        self.draft_write.set(False)
        self.reuse = None
        self.imported_private = is_private
        self.show_fields()
        for tab in (1,2):
            self.book.tab(tab,state='normal')
        if is_private:
            self.editor.load(private)
            self.account_required = data['account_required']
            self.book.select(1)
            return
        for key,var in self.values.items():
            var.set(str(data[key]))
        profile = cfg.editor_profile(data,self.original)
        self.editor.load(profile)
        self.editor.account.set('')
        self.editor.environment.set(data['environment'])
        self.account_required = data['account_required']
        if self.account_required:
            self.book.select(1)
            self.manager.notice.set('导入的配置已隐藏资金账号，请填写本机账户后保存。')

    def submit(self):
        m = self.manager
        if m.db.default() != m.record or (m.runtime and not m.db.matches(m.record[0], m.record[3])):
            raise ValueError('默认配置已变化，请重新打开设置。')
        # 内嵌账户页可能跨越一次独立网络保存，生成新配对时继承最新的部署位置和监听配置。
        initial = m.locations() if self.account_only else self.initial
        loc = dict(initial) if self.account_only else {k:v.get().strip() for k,v in self.values.items()}
        loc['port'] = int(loc['port'])
        network._validate_hosts(loc['listen'],loc['server'],loc['port'])
        target, qmt = Path(loc['pair']), Path(loc['qmt'])
        model_path(qmt, loc['model'])
        for key in ('sdk','license'):
            if (loc[key] != initial[key] and not self.reuse and
                    (not Path(loc[key]).is_absolute() or not Path(loc[key]).is_file())):
                raise ValueError('请核对本机路径：'+cfg.LABELS[key])
        if not target.is_absolute():
            raise ValueError('请选择绝对配对目录。')
        if self.reuse is not None and target != self.reuse:
            raise ValueError('请点「沿用已有配对」选择需要使用的目录。')
        if not self.reuse and self.account_required and self.editor.backend.get() != '本地仿真' and not self.editor.account.get().strip():
            raise ValueError('请填写导入配置所需的股票资金账号。')
        profile = self.editor.base if self.reuse else self.editor.snapshot()
        if self.paper_settings_only(profile):
            m.db.save_paper_defaults(m.record[3],self.saved_paper,profile['paper_broker'],self.original['paper_broker'])
            self.saved_paper = profile['paper_broker']
            m.notice.set('已保存下次初始化参数，当前仿真账本继续运行。')
            return
        before, after = cfg.portable(initial,self.original), cfg.portable(loc,profile)
        old_id = (self.original.get('trade_binding') or {}).get('account_id')
        new_id = (profile.get('trade_binding') or {}).get('account_id')
        generate = self.generates_pair(profile,target)
        if generate:
            if m.runtime and target == m.pair:
                target = next_pair(m.pair)
            if target.exists() or not target.parent.is_dir():
                raise ValueError('新配对需要已有父目录下尚不存在的目录；复用已有配对请选择「沿用已有配对」。')
            if not all(Path(loc[k]).is_absolute() and Path(loc[k]).is_file() for k in ('sdk','license')):
                raise ValueError('请核对本机配套解释器和许可证文件。')
        enable_writes = generate and self.draft_write.get()
        if enable_writes:
            binding = profile.get('trade_binding') or {}
            if unavailable_reason(profile) or self.write_target != (Path(loc['pair']),new_id,binding.get('account_environment')):
                raise ValueError('资金账户或配对已变化，请重新选择交易写入。')
            environment = '实盘' if binding['account_environment'] == 'live' else '仿真盘'
            if not messagebox.askyesno('启用新配对交易写入',
                    f'为{environment}账户（尾号 {new_id[-4:]}）生成读写配对？获该账户授权的客户端可下单和撤单。',
                    parent=m.root,default=messagebox.NO):
                return
        if not (generate or self.reuse or before != after or old_id != new_id):
            m.reload()
            m.notice.set('配置没有变更。')
            return
        runtime, expected, reuse = m.runtime, self.expected, self.reuse
        previous = Path(m.record[0]) if m.record else None
        # 即使配对清单损坏，原目录仍可能由 Proxy 持有。恢复时也须核对其所有权。
        old_runtime = runtime
        if not old_runtime and previous and previous.is_dir():
            old_runtime = ProxyRuntime(previous)
        replacing = previous is not None and (target != previous or generate or not runtime)
        net_changed = any(loc[k] != initial[k] for k in ('listen','server','port'))
        def persist():
            if old_runtime and replacing:
                state = old_runtime.status()
                if state['pid'] or state['state'] not in ('stopped','faulted') or old_runtime.autostart_enabled():
                    raise ValueError('请先在运行状态页停止原 Proxy，并在设置中关闭其登录自启，再切换配对。')
            if reuse and not m.db.matches(reuse,self.reuse_digest):
                raise ValueError('所选配对已变化，请重新选择并核对。')
            if generate:
                new_pair(target,Path(loc['sdk']),Path(loc['license']),BASE_PROFILE,loc['listen'],loc['server'],loc['port'],
                         approved_profile=json.dumps(profile).encode('utf-8'))
            elif net_changed and not reuse:
                network.save_settings(target,loc['listen'],loc['server'],loc['port'],self.network_revision)
            def activate():
                m.db.activate(target,qmt,loc['model'],loc['sdk'],loc['license'],expected,recover=bool(m.record and not runtime))
            if enable_writes:
                # 锁住新实例的启停，只有核验并登记成功的目标才允许写入初始模式。
                with ProxyRuntime(target)._command():
                    verify_manifest(target)
                    config = json.loads((target/'proxy.json').read_bytes())
                    paired = config['channel']['profile']
                    if unavailable_reason(paired) or paired.get('trade_binding') != profile['trade_binding']:
                        raise ValueError('生成的账户绑定与确认内容不一致。')
                    activate()
                    try:
                        trade_mode.change(target,config['source_id'],False,True)
                    except (OSError, ValueError, sqlite3.Error) as exc:
                        return f'配对已保存，交易模式设置失败：{exc}。请在「账户与能力」核对当前模式。'
            else:
                activate()
        def work():
            if old_runtime:
                with old_runtime._command():
                    if m.db.default() != m.record or (m.runtime and not m.db.matches(m.record[0], m.record[3])):
                        raise ValueError('默认配置已变化，请重新打开设置。')
                    return persist()
            return persist()
        def done(warning):
            m.reload()
            if (generate or runtime is None) and m.runtime:
                m.section.set('QMT Agent')
                m.select_section()
                m.show_page(True)
                notice = (f'新配对已保存，请安装 / 更新 QMT Agent 模型「{m.model}」，并在 WT 更换客户端凭据。'
                          if generate else '配对已就绪，请核对模型及安装位置。')
                m.notice.set(notice if not warning else f'{warning} {notice}')
            elif net_changed and runtime and not reuse:
                m.network_saved(m.runtime)
            else:
                m.notice.set('配置已保存。')
        m.job('正在核验并保存默认实例…',work,done)
