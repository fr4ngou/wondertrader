"""Windows 管理器的配对能力编辑器。草稿只在内存中存在，提交时生成新的配对输入。"""
from functools import lru_cache
import copy
import json

from guanheng_qmt_shm_agent.trading_contract import TradingKernelError, validate_trade_binding
from proxy import paper_config
from proxy.collection_profile import collection_symbols
from proxy.trade_mode import WRITE_OPERATIONS
from .setup import ADAPTER, BASE_PROFILE

MARKET = {'GetSnapshot': '行情快照', 'SetSymbols': '订阅证券', 'PollQuotes': '读取推送',
          'QueryBars': '历史 K 线', 'QueryTicks': '历史 Tick', 'QueryAdjustmentFactors': '复权因子',
          'GetInstrument': '证券资料', 'ListInstruments': '证券目录', 'GetTradingDays': '交易日历'}
PERIODS = {'1m': '1 分钟', '5m': '5 分钟', '1d': '日线'}


@lru_cache(maxsize=1)
def _account_template():
    """编辑时重复引用包内的公开账户模板。"""
    return json.loads((ADAPTER/'proxy/account-reports.readonly.example.json').read_bytes())


def compose(base, market, periods, account, environment, paper=None):
    """保留配对的行情口径和私有参数；新实例重新绑定登录会话及运行时读写开关。"""
    value = copy.deepcopy(base)
    value.pop('interactive_user_sid', None)
    was_paper = value.pop('paper_broker', None) is not None
    if was_paper or paper is not None:
        value.pop('trade_binding', None)
        value.pop('account_binding', None)
    if paper is not None:
        value['paper_broker'] = paper_config.settings(paper)
        account, environment = paper_config.BINDING, 'simulation'
    if periods and 'QueryBars' not in market:
        raise ValueError('历史补数需要勾选「历史 K 线」。')
    if 'QueryBars' in market and 'GetTradingDays' not in market:
        raise ValueError('查询历史 K 线需要勾选「交易日历」。')
    if ('SetSymbols' in market) != ('PollQuotes' in market):
        raise ValueError('行情订阅需要同时选择「订阅证券」和「读取推送」。')
    if 'SetSymbols' in market and 'GetSnapshot' not in market:
        raise ValueError('订阅开始时需要发送基线快照，请勾选「行情快照」。')
    template = _account_template()
    operations = set(value['operations']) - MARKET.keys() - {'PrepareHistory'} - set(WRITE_OPERATIONS)
    operations.update(market)
    value['download_periods'] = list(periods)
    if periods:
        operations.add('PrepareHistory')
    old_binding = value.pop('trade_binding', None)
    old_currency = value.pop('account_binding', None)
    value['writes_enabled'] = False
    if account:
        binding = dict(old_binding or template['trade_binding'], account_id=account, account_environment=environment)
        if paper is not None:
            binding.update(binding_id=paper_config.BINDING, strategy_name=paper_config.BINDING)
        binding.pop('symbol_rules', None)
        binding['schema_version'] = 'qmt.trade-binding.v2'
        operations.update(WRITE_OPERATIONS)
        value['writes_enabled'] = True
        try:
            value['trade_binding'] = validate_trade_binding(binding, allow_simulation=True)
        except TradingKernelError as exc:
            raise ValueError('请核对资金账号及账户绑定配置。') from exc
        if not old_binding:
            operations.update(template['operations'])
        if old_currency or not old_binding:
            value['account_binding'] = dict(old_currency or template['account_binding'],
                                            account_id=account, account_environment=environment)
    else:
        operations.difference_update(template['operations'])
    value['operations'] = sorted(operations)
    paper_config.market_profile(value)
    return value


def business_profile(base, account_id, binding_id='', *, environment='live'):
    """构建业务主通道的静态全能力配对（不含 paper_broker），使本地仿真/柜台切换无需改 Agent。"""
    clean_account = (account_id or '').strip()
    clean_binding = (binding_id or '').strip()
    if not clean_account:
        raise ValueError('请填写业务账户资金账号')
    if clean_account == '000000':
        raise ValueError('000000 仅为示例，请填写本机 QMT 的资金账号')
    if environment not in ('live', 'simulation'):
        raise ValueError('账户环境必须为 live 或 simulation')
    value = compose(base, set(MARKET.keys()), list(PERIODS.keys()), clean_account, environment, paper=None)
    value.pop('paper_broker', None)
    if clean_binding:
        updated_binding = dict(value['trade_binding'], binding_id=clean_binding, strategy_name=clean_binding)
        value['trade_binding'] = validate_trade_binding(updated_binding, allow_simulation=True)
    return value


def describe_static_capabilities(profile):
    """提取配对固化在 strategy.py 中的只读能力描述，用于 UI 展示。"""
    prof = profile or {}
    ops = list(prof.get('operations') or ())
    op_set = set(ops)
    scope = collection_symbols(prof)
    binding = prof.get('trade_binding') or {}
    account = prof.get('account_binding') or {}
    trade_ops = [op for op in ('PlaceLimitOrder', 'CancelOrder', 'PollTradeReports') if op in op_set]
    acct_ops = [op for op in ('GetAccount', 'ListPositions', 'ListOrders', 'ListFills') if op in op_set]
    return {
        'role': 'collection' if scope is not None else 'business',
        'binding_id': binding.get('binding_id') or account.get('binding_id') or '',
        'account_id': binding.get('account_id') or account.get('account_id') or '',
        'market_operations': [op for op in MARKET if op in op_set],
        'market_labels': [label for op, label in MARKET.items() if op in op_set],
        'download_periods': list(prof.get('download_periods') or ()) if 'PrepareHistory' in op_set else [],
        'trade_operations': trade_ops,
        'account_operations': acct_ops,
        'writes_enabled': bool(prof.get('writes_enabled')),
        'collection_symbol_count': len(scope) if scope is not None else 0,
    }


class CapabilityEditor:
    def __init__(self, page, switch_images):
        import tkinter as tk
        from tkinter import ttk
        self.page = page
        self.source = ttk.Label(page, style='Section.TLabel')
        self.source.pack(anchor='w')
        market = ttk.LabelFrame(page, text='行情与历史', padding=6)
        market.pack(fill='x', pady=5)
        self.market = {}
        for i, (key, title) in enumerate(MARKET.items()):
            var = tk.BooleanVar(master=page)
            ttk.Checkbutton(market, text=title, variable=var).grid(row=i//4, column=i%4, sticky='w', padx=8)
            self.market[key] = var
        downloads = ttk.Frame(page)
        downloads.pack(fill='x')
        ttk.Label(downloads, text='允许缺 K 线时下载').pack(side='left', padx=(0,8))
        self.periods = {}
        for key, title in PERIODS.items():
            var = tk.BooleanVar(master=page)
            ttk.Checkbutton(downloads, text=title, variable=var).pack(side='left')
            self.periods[key] = var
        account = ttk.LabelFrame(page, text='资金、持仓、委托与成交回报', padding=7)
        account.pack(fill='x', pady=6)
        self.backend = tk.StringVar(master=page,value='QMT 柜台')
        ttk.Combobox(account,state='readonly',width=12,values=('QMT 柜台','本地仿真'),
                     textvariable=self.backend).pack(anchor='w')
        self.qmt_fields = ttk.Frame(account)
        self.qmt_fields.pack(fill='x')
        self.paper_fields = ttk.Frame(account)
        self.paper_values = {}
        for i,(key,label) in enumerate((('initial_cash','初始资金（元）'),('commission_bps','佣金（万分比）'),
                                        ('minimum_fee','每单最低佣金（元）'),('sell_tax_bps','股票卖出税（万分比）'),
                                        ('t0_etfs','T+0 ETF（逗号分隔）'))):
            var = tk.StringVar(master=page)
            self.paper_values[key] = var
            ttk.Label(self.paper_fields,text=label).grid(row=i//2,column=(i%2)*2,sticky='w')
            ttk.Entry(self.paper_fields,textvariable=var,width=18).grid(row=i//2,column=(i%2)*2+1,sticky='w',padx=6)
        self.backend.trace_add('write',self.show_backend)
        account = self.qmt_fields
        ttk.Label(account, text='股票资金账号').pack(side='left')
        self.account = tk.StringVar(master=page)
        ttk.Entry(account, textvariable=self.account, width=22, show='•').pack(side='left', padx=8)
        self.environment = tk.StringVar(master=page)
        self.env_text = tk.StringVar(master=page)
        self.environment.trace_add('write', lambda *_: self.env_text.set('实盘' if self.environment.get() == 'live' else '仿真盘'))
        ttk.Checkbutton(account, textvariable=self.env_text, variable=self.environment, onvalue='live',
                        offvalue='simulation', image=switch_images, compound='left', style='TButton').pack(side='left')

    def show_backend(self, *_):
        self.qmt_fields.pack_forget()
        self.paper_fields.pack_forget()
        (self.paper_fields if self.backend.get() == '本地仿真' else self.qmt_fields).pack(fill='x')

    def load(self, profile=None):
        self.from_pair = profile is not None
        self.base = profile if profile is not None else json.loads(BASE_PROFILE.read_bytes())
        self.source.configure(text='当前实例的能力 · 编辑后生成新配对' if profile is not None else '新实例能力')
        ops = self.base['operations']
        for key, var in self.market.items():
            var.set(key in ops)
        for key, var in self.periods.items():
            var.set('PrepareHistory' in ops and key in self.base.get('download_periods', []))
        binding = self.base.get('trade_binding') or {}
        paper = self.base.get('paper_broker')
        self.backend.set('本地仿真' if paper is not None else 'QMT 柜台')
        for key,value in paper_config.settings(paper or {}).items():
            self.paper_values[key].set(','.join(value) if key=='t0_etfs' else value)
        self.account.set(binding.get('account_id', '') if paper is None else '')
        self.environment.set(binding.get('account_environment', 'simulation'))

    def snapshot(self):
        paper = None
        if self.backend.get() == '本地仿真':
            paper = {key:var.get().strip() for key,var in self.paper_values.items()}
            paper['t0_etfs'] = [code.strip().upper() for code in paper['t0_etfs'].replace('，',',').split(',') if code.strip()]
        return compose(self.base, [k for k,v in self.market.items() if v.get()],
                       [k for k,v in self.periods.items() if v.get()], self.account.get().strip(),
                       self.environment.get(), paper)
