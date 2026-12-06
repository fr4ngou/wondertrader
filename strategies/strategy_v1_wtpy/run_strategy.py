"""八 ETF 在线运行。账户的仿真或实盘类型由 QMT Proxy 选择。"""
import argparse
from datetime import date, datetime
import json
import os
from pathlib import Path
import shutil
import sys
import threading

from wtpy import BaseHftStrategy, EngineType, WtEngine
from guanheng_strategy_v1 import CycleExit, RetainedInput, SYMBOLS
from live_account import Broker
from live_execution import Execution, money
from observe import ResonanceObserver, SHANGHAI, wt_symbol


class Online(BaseHftStrategy):
    """复用八 ETF 的观察器和原价核验，通过同一 wtpy HFT 上下文接收通道与委托事件。"""
    def __init__(self, journal, broker, source, freshness, unit):
        super().__init__('resonance_v1')
        self.journal = journal
        self.broker = broker
        self.source = source
        self.freshness = freshness
        self.observer = ResonanceObserver(self.read_input, self.decide, self.issue, volume_unit=unit)
        prior = journal.get('decision')
        if prior:
            self.observer.last_cutoff = datetime.fromisoformat(prior['decision_cutoff'])
            self.observer.last_digest = prior['input_sha256']
            self.observer.previous_exits = tuple(CycleExit(e['symbol'], e['cycle_id'],
                date.fromisoformat(e['trade_date']), e['path']) for e in prior['next_exits'])
        self.ready = threading.Event()
        self.codes = {wt_symbol(s): s for s in SYMBOLS}
        self.quotes = {}
        self.tick_lock = threading.Lock()
        self.minute = None
        self.last_issue = None

    def on_init(self, ctx):
        self.observer.context = ctx
        for code in self.codes:
            ctx.stra_sub_ticks(code)

    def on_channel_ready(self, ctx):
        self.ready.set()
        print('WT on_channel_ready', flush=True)

    def on_channel_lost(self, ctx):
        self.ready.clear()
        print('WT on_channel_lost', flush=True)

    def issue(self, reason):
        if reason == 'observer_callback_failed' and self.last_issue:
            return
        if self.last_issue != reason:
            print(reason, flush=True)
            self.last_issue = reason

    def read_input(self):
        return self.input

    def decide(self, decision):
        try:
            self.journal.plan(decision, {c.symbol:c.quantity for c in self.request.cycles},
                              self.prices, self.snapshot)
        except ValueError as exc:
            self.issue(str(exc))
            raise

    def on_tick(self, ctx, code, tick):
        if code not in self.codes or not self.ready.is_set():
            return
        if not self.tick_lock.acquire(blocking=False):
            return
        try:
            stamp = datetime.strptime(f"{tick['action_date']:08d}{tick['action_time']:09d}",
                                      '%Y%m%d%H%M%S%f').replace(tzinfo=SHANGHAI)
            price = money(tick['price'])
            now = datetime.now(SHANGHAI)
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
            self.snapshot = self.broker.snapshot(int(now.strftime('%Y%m%d')))
            if not self.journal.reconcile(self.snapshot):
                self.issue('等待原委托、逐笔成交和持仓一致')
                return
            self.input = json.loads(self.source.read_bytes())
            self.request = RetainedInput.from_dict(self.input)
            self.prices = {s:q[0] for s,q in self.quotes.items()}
            # 每次恢复均重新核验输入，即使本进程已见过相同的决策时刻。
            if not self.observer.evaluate(ctx, recheck=True):
                return
            now = datetime.now(SHANGHAI)
            if (now >= self.request.cycles_valid_until
                    or now.timestamp()-self.snapshot['oldest_ms']/1000 > self.freshness
                    or not session.isInTradingTime(now.hour*100+now.minute, True)
                    or any((now-ts).total_seconds() > self.freshness for _,ts in self.quotes.values())):
                return

            def submit(symbol, delta, limit):
                if not self.ready.is_set():
                    raise ValueError("提交前通道断开，需要核查")
                action = ctx.stra_buy if delta > 0 else ctx.stra_sell
                ids = action(wt_symbol(symbol),float(limit),abs(delta),'resonance_v1')
                print('WT 委托返回', symbol, ids, flush=True)
            self.journal.dispatch(self.snapshot,self.prices,submit)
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
    a = p.parse_args()
    cfgpath = a.config.resolve(strict=True)
    cfg = json.loads(cfgpath.read_bytes())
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
    engine = None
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
        if cfg.get('history_loader'):
            data['history_loader'] = json.loads(path('history_loader').read_bytes())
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
        strategy = Online(journal,broker,path('current_input'),freshness,cfg['volume_unit'])
        engine.add_hft_strategy(strategy,trader='resonance')
        engine.run(True)
        try:
            while True:
                threading.Event().wait(1)
        except KeyboardInterrupt:
            pass
    finally:
        if engine is not None:
            engine.release()
        if broker is not None:
            broker.channel.close()
        journal.close()


if __name__ == '__main__':
    main()
