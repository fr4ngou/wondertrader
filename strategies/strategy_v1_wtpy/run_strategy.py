"""八 ETF 在线运行。账户的仿真或实盘类型由 QMT Proxy 选择。"""
import argparse
import ctypes
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import sys
import threading

from wtpy import BaseHftStrategy, EngineType, WtEngine
from guanheng_strategy_v1 import CycleExit, RetainedConfig, SYMBOLS, evaluate_current_view, validate_retained_configuration
from live_account import Broker
from live_execution import Execution, money
from live_input import LiveInputs
from observe import SHANGHAI, wt_symbol


class Online(BaseHftStrategy):
    """WT 推送盘中行情并执行委托；策略用同一配对的日线和交易观测组装当前决策。"""
    def __init__(self, journal, broker, configuration, freshness, history_start=None, *, clock=None):
        super().__init__('resonance_v1')
        self.journal = journal
        self.broker = broker
        self.freshness = freshness
        self.clock = clock or (lambda: datetime.now(SHANGHAI))
        self.inputs = LiveInputs(broker, configuration)
        anchor = journal.get('history_start')
        if anchor and history_start and date.fromisoformat(anchor) != history_start:
            raise ValueError('历史起点与已有策略账本不同')
        self.history_start = date.fromisoformat(anchor) if anchor else history_start
        self.history_day = None
        self.market = None
        self.ready = threading.Event()
        self.stopping = threading.Event()
        self.channel_generation = 0
        self.quote_generation = 0
        self.codes = {wt_symbol(s): s for s in SYMBOLS}
        self.quotes = {}
        self.tick_lock = threading.Lock()
        self.minute = None
        self.last_issue = None

    def on_init(self, ctx):
        for code in self.codes:
            ctx.stra_sub_ticks(code)

    def on_channel_ready(self, ctx):
        self.ready.set()
        print('WT on_channel_ready', flush=True)

    def on_channel_lost(self, ctx):
        self.ready.clear()
        self.channel_generation += 1
        print('WT on_channel_lost', flush=True)

    def issue(self, reason):
        if self.last_issue != reason:
            print(reason, flush=True)
            self.last_issue = reason

    def market_for(self, day, cycles):
        if self.history_day != day:
            # 从一年的交易日预热百日均线及后续信号。首次成功后固定起点，重启继续同一段历史。
            origin = self.history_start or day - timedelta(days=365)
            if self.history_start is None:
                for cycle in cycles:
                    if cycle.opened_at:
                        origin = min(origin, cycle.opened_at.astimezone(SHANGHAI).date())
            days = self.broker.trading_days(origin, day + timedelta(days=1))
            if len(days) < 2 or days[-1] != day:
                raise ValueError('等待沪深共同交易日')
            market = self.inputs.history(days[:-1], self.clock)
            with self.journal.db:
                self.journal.put('history_start', origin.isoformat())
            self.history_start, self.history_day, self.market = origin, day, market
        return self.market

    @staticmethod
    def previous_exits(prior, cycles):
        if not prior:
            return ()
        active = {(c.symbol, c.cycle_id) for c in cycles if c.quantity}
        return tuple(CycleExit(e['symbol'], e['cycle_id'], date.fromisoformat(e['trade_date']), e['path'])
                     for e in prior['next_exits'] if (e['symbol'], e['cycle_id']) in active)

    def on_tick(self, ctx, code, tick):
        if code not in self.codes or self.stopping.is_set() or not self.ready.is_set():
            return
        if not self.tick_lock.acquire(blocking=False):
            return
        try:
            if self.stopping.is_set():
                return
            generation = self.channel_generation
            if generation != self.quote_generation:
                self.quotes.clear()
                self.quote_generation = generation
            stamp = datetime.strptime(f"{tick['action_date']:08d}{tick['action_time']:09d}",
                                      '%Y%m%d%H%M%S%f').replace(tzinfo=SHANGHAI)
            price = money(tick['price'])
            now = self.clock()
            if price <= 0 or not 0 <= (now-stamp).total_seconds() <= self.freshness:
                return
            self.quotes[self.codes[code]] = (price, stamp)
            minute = now.replace(second=0, microsecond=0)
            if self.minute == minute or len(self.quotes) != len(self.codes):
                return
            if any((now-ts).total_seconds() > self.freshness for _,ts in self.quotes.values()):
                return
            session = ctx.stra_get_sessinfo(code)
            if not session or not session.isInTradingTime(now.hour*100+now.minute, True):
                return
            self.minute = minute
            snapshot = self.broker.snapshot(int(now.strftime('%Y%m%d')))
            if not self.journal.reconcile(snapshot):
                self.issue('等待原委托、逐笔成交和持仓一致')
                return
            cycles = self.journal.cycles(snapshot)
            market = self.market_for(now.date(), cycles)
            cutoff = self.clock()
            valid_until = datetime.fromtimestamp(snapshot['oldest_ms'] / 1000, SHANGHAI) + timedelta(seconds=self.freshness)
            prior = self.journal.get('decision')
            if cutoff >= valid_until:
                self.issue('账户快照已过期，下一轮重新查询')
                return
            if prior and cutoff <= datetime.fromisoformat(prior['decision_cutoff']):
                self.issue('等待晚于上次决策的观测')
                return
            if int(cutoff.strftime('%Y%m%d%H%M')) > ctx.stra_get_date() * 10000 + ctx.stra_get_time():
                self.issue('等待 WT 时钟追上决策时刻')
                return
            request = self.inputs.request(market, cycles, self.previous_exits(prior, cycles),
                captured_at=datetime.fromtimestamp(snapshot['newest_ms'] / 1000, SHANGHAI),
                valid_until=valid_until, cutoff=cutoff)
            decision = evaluate_current_view(request).to_dict()
            now = self.clock()
            if (self.stopping.is_set() or not self.ready.is_set() or self.channel_generation != generation
                    or now >= valid_until or now.date() != stamp.date()
                    or not session.isInTradingTime(now.hour*100+now.minute, True)
                    or any(not 0 <= (now-ts).total_seconds() <= self.freshness for _,ts in self.quotes.values())):
                return
            prices = {s: quote[0] for s, quote in self.quotes.items()}
            self.journal.plan(decision, {c.symbol: c.quantity for c in cycles}, prices, snapshot)

            def submit(symbol, delta, limit):
                if self.stopping.is_set() or not self.ready.is_set() or self.channel_generation != generation:
                    raise ValueError("提交前通道断开，需要核查")
                action = ctx.stra_buy if delta > 0 else ctx.stra_sell
                ids = action(wt_symbol(symbol),float(limit),abs(delta),'resonance_v1')
                print('WT 委托返回', symbol, ids, flush=True)
            self.journal.dispatch(snapshot, prices, submit)
            self.last_issue = None
        except Exception as exc:
            self.issue(f'暂停本轮 {type(exc).__name__}: {exc}')

        finally:
            self.tick_lock.release()

    def on_trade(self, ctx, localid, code, isBuy, qty, price, userTag):
        print('WT on_trade', localid, code, qty, price, flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for key in ('config','native','demo'):
        p.add_argument('--'+key, type=Path, required=True)
    p.add_argument('--managed-directory', type=Path)
    p.add_argument('--control-id')
    p.add_argument('--configuration-sha256')
    a = p.parse_args()
    cfgpath = a.config.resolve(strict=True)
    data = cfgpath.read_bytes()
    control = None
    if any((a.managed_directory, a.control_id, a.configuration_sha256)):
        if not all((a.managed_directory, a.control_id, a.configuration_sha256)):
            p.error('受管运行需要控制目录、启动代和配置摘要')
        from guanheng_wt_runtime.wtpy_control import WtpyControl
        control = WtpyControl(a.managed_directory, a.control_id, data, a.configuration_sha256)
    cfg = json.loads(data)
    def path(key):
        if not cfg.get(key):
            raise ValueError('请填写 '+key)
        return (cfgpath.parent/cfg[key]).resolve()
    native, demo = a.native.resolve(strict=True), a.demo.resolve(strict=True)
    root = path('state_dir')
    root.mkdir(exist_ok=True,parents=True)
    client_path = path('client_config')
    client = json.loads(client_path.read_bytes())
    for key in ('ca_file','cert_file','key_file','client_id_file'):
        client[key] = str((client_path.parent/client[key]).resolve(strict=True))
    import hashlib
    budget, reserve = money(cfg['capital_cny']), money(cfg['fee_reserve_cny'])
    freshness = float(cfg['freshness_seconds'])
    if not budget > reserve > 0 or not 0 < freshness < float('inf'):
        raise ValueError('需要有效的专用资金、费用预留及行情有效期')
    if not cfg.get('binding_id') or not cfg.get('source_id'):
        raise ValueError('需要指定账户绑定与来源')
    identity = dict(source=cfg['source_id'], binding=cfg['binding_id'], capital=str(budget),
                    fee_reserve_cny=str(reserve), symbols=sorted(SYMBOLS),
                    ca=hashlib.sha256(Path(client['ca_file']).read_bytes()).hexdigest(),
                    client=Path(client['client_id_file']).read_text().strip())
    journal = Execution(root, identity)
    sys.path.insert(0,str(path('sdk_dir')))
    broker = None
    engine = strategy = shutdown_hft = None
    stop_deadline = None
    try:
        state_db = root/'commands.sqlite'
        broker = Broker(client, identity['binding'], identity['source'], state_db, freshness)
        # WT 相对目录保存委托映射及策略持仓，跨版本沿用同一私有运行目录。
        os.chdir(root)
        for group, name in [('traders','TraderQmtProxy'),('parsers','ParserQmtProxy')]:
            dest = root/group
            dest.mkdir(exist_ok=True)
            shutil.copy2(native/(name+'.dll'),dest/(name+'.dll'))
        shutil.copy2(demo/'hft_fut/logcfg.yaml', root/'logcfg.yaml')
        basefile = path('basefiles')
        base = json.loads(basefile.read_bytes())
        base = {k:str((basefile.parent/base[k]).resolve(strict=True))
                for k in ('contract','commodity','session','holiday')}
        data = {'store':{'path':str(path('storage'))}}
        config = dict(basefiles=base, env=dict(name='hft',mode='product',product=dict(session='TRADING')),
                      bspolicy=str(demo/'hft_fut/actpolicy.yaml'), data=data,
                      parsers=[dict(active=True,id='quotes',module='ParserQmtProxy',proxy=client,
                                    code=','.join(wt_symbol(s).replace('.ETF.','.') for s in SYMBOLS))],
                      traders=[dict(active=True,id='resonance',module='TraderQmtProxy',proxy=client,
                                    writes_enabled=True,binding_id=identity['binding'],state_db=str(state_db))])
        (root/'wt.json').write_text(json.dumps(config,ensure_ascii=True),encoding='ascii')
        engine = WtEngine(EngineType.ET_HFT,logCfg='logcfg.yaml',genDir=str(root/'generated'))
        engine.init(str(basefile.parent),'wt.json')
        engine.commitConfig()
        # 使用 wtpy 已装载的同一 Porter 模块，避免不同绝对路径得到第二个 runner。
        shutdown_hft = getattr(engine.__wrapper__.api, 'shutdown_hft_porter', None)
        if shutdown_hft is not None:
            shutdown_hft.argtypes, shutdown_hft.restype = [], ctypes.c_bool
        if control and shutdown_hft is None:
            raise RuntimeError('受管运行需要重新编译的 WtPorter.dll')
        prior = journal.get('decision') or {}
        configuration = RetainedConfig('wtpy-online-v1', cfg.get('budget_fraction', prior.get('budget_fraction', 0.8)))
        validate_retained_configuration(configuration)
        history_start = date.fromisoformat(cfg['history_start']) if cfg.get('history_start') else None
        strategy = Online(journal, broker, configuration, freshness, history_start)
        engine.add_hft_strategy(strategy,trader='resonance')
        engine.run(True)
        if control:
            control.ready()
        try:
            while True:
                if control:
                    stop_deadline = control.stop_deadline()
                    if stop_deadline is not None:
                        break
                    state = 'connected' if strategy.ready.is_set() else (
                        'disconnected' if strategy.channel_generation else 'waiting')
                    control.channel(state)
                strategy.stopping.wait(.2 if control else 1)
        except KeyboardInterrupt:
            pass
    finally:
        if strategy is not None:
            strategy.stopping.set()
        try:
            if broker is not None:
                # 先唤醒可能正在获取账户或历史的回调。交易插件独占自己的回报连接。
                broker.channel.close()
            if shutdown_hft is not None:
                if not shutdown_hft():
                    raise RuntimeError('WT HFT 未确认正常停机')
            elif engine is not None:
                engine.release()
        finally:
            journal.close()
    if control and stop_deadline is not None:
        control.closed(stop_deadline)


if __name__ == '__main__':
    main()
