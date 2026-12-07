"""八 ETF 原生 CTA。WT 分钟回调推进模型，券商快照确认实际持仓。"""
from datetime import datetime, timedelta
from decimal import Decimal
import json
from threading import Lock

from wtpy import BaseCtaStrategy
from guanheng_strategy_v1 import CycleExit, PositionCycle, RetainedConfig, RetainedInput, SYMBOLS, evaluate_current_view
from market import build_daily_market
from strategy import Candle, SHANGHAI, wt_symbol, _digest


def actual(snapshot):
    positions = {s: q for s, (q, _) in snapshot['positions'].items() if q}
    if snapshot['working'] or positions.keys() - set(SYMBOLS):
        raise ValueError('需要专用账户，且原委托必须已终结')
    return positions


def check_recovery(folder, state, snapshot):
    positions = actual(snapshot)
    expected = state.get('targets', {})
    if positions != expected:
        raise ValueError('券商实际持仓与上次目标不一致，请核对原委托')
    commands = folder/'.online/commands.sqlite'
    if commands.is_file():
        from contextlib import closing
        import sqlite3
        with closing(sqlite3.connect(commands.as_uri()+'?mode=ro', uri=True)) as db:
            if db.execute('SELECT 1 FROM commands WHERE pending=1 LIMIT 1').fetchone():
                raise ValueError('交易插件仍有结果未知的命令，请核对后重启')
    for file in ('portfolio/datas.json', 'stradata/resonance_v1.json'):
        path = folder/'generated'/file
        doc = json.loads(path.read_bytes()) if path.exists() else {}
        saved = {p['code']: p['volume'] for p in doc.get('positions', []) if p['volume']}
        if doc.get('signals') or saved != {wt_symbol(s): q for s, q in expected.items()}:
            raise ValueError('WT 保存的持仓或待执行信号与券商状态不一致')


class Online(BaseCtaStrategy):
    def __init__(self, params, account, source, journal, clock=lambda: datetime.now(SHANGHAI), allow_download=True):
        super().__init__('resonance_v1')
        self.params, self.account, self.source, self.journal = params, account, source, journal
        self.clock, self.allow_download = clock, allow_download
        self.market = self.market_day = self.minute = self.last_error = None
        self.execution_enabled = False
        self.config = RetainedConfig('wtpy-online-v1', params['budget_fraction'])
        self.ticks = {}
        self.callback_lock = Lock()

    def on_init(self, ctx):
        for symbol in SYMBOLS:
            code = wt_symbol(symbol)
            ctx.stra_sub_ticks(code)
            ctx.stra_prepare_bars(code, 'd1', 2)
            ctx.stra_prepare_bars(code+'-', 'd1', 2)
        ctx.stra_prepare_bars(wt_symbol('510300.SH'), 'm1', 2, isMain=True)

    def on_tick(self, ctx, code, tick):
        stamp = datetime.strptime(f"{tick['action_date']:08d}{tick['action_time']:09d}", '%Y%m%d%H%M%S%f').replace(tzinfo=SHANGHAI)
        price = Decimal(str(tick['price']))
        if price.is_finite() and price > 0:
            self.ticks[code] = price, stamp
            if len(self.ticks) == len(SYMBOLS):
                self.on_calculate(ctx)

    def daily(self, ctx, today):
        if self.market_day == today:
            return self.market
        origin = today - timedelta(days=365)
        calendar = self.account.trading_days(origin, today + timedelta(days=1))
        if not calendar or calendar[-1] != today:
            raise ValueError('尚未取得今日沪深交易日历')
        days = calendar[:-1]

        def read_pair(symbol, dates, labels):
            code = wt_symbol(symbol)
            pair = []
            for suffix, adjustment in (('', 'none'), ('-', 'front_ratio')):
                data = ctx.stra_get_bars(code+suffix, 'd1', len(days)+1)
                rows = tuple(Candle(int(r['date']), *(float(r[k]) for k in
                    ('open','high','low','close','volume','turnover'))) for r in data.ndarray
                    if labels[0] <= int(r['date']) <= labels[-1]) if data is not None else ()
                if tuple(r.trading_day for r in rows) != labels:
                    start = datetime.combine(dates[0], datetime.min.time(), SHANGHAI)
                    end = datetime.combine(today, datetime.min.time(), SHANGHAI)
                    result = self.source.query(code, 'd1', start, end, as_of=self.clock(),
                        adjustment=adjustment, allow_download_if_missing=self.allow_download)
                    rows = tuple(Candle(int(b.start.strftime('%Y%m%d')), b.open,b.high,b.low,b.close,b.volume,b.amount)
                                 for b in result.bars)
                    if not result.complete or tuple(r.trading_day for r in rows) != labels:
                        raise ValueError(f'{code}{suffix} 缺少共同交易日')
                pair.extend((_digest(rows), rows))
            return pair

        self.market = build_daily_market(days, self.clock, read_pair, 'wt-live-front-ratio')
        self.market_day = today
        return self.market

    def on_calculate(self, ctx):
        if not self.callback_lock.acquire(blocking=False):
            return
        try:
            self.calculate(ctx)
            self.last_error = None
        except Exception as exc:
            if str(exc) != self.last_error:
                print('暂停八 ETF 本轮计算', exc, flush=True)
                self.last_error = str(exc)
        finally:
            self.callback_lock.release()

    def calculate(self, ctx):
        now = self.clock()
        minute = now.replace(second=0, microsecond=0)
        hhmm = now.hour*100 + now.minute
        if (self.minute == minute or ctx.stra_get_date() != int(now.strftime('%Y%m%d'))
                or not (930 <= hhmm < 1130 or 1300 <= hhmm < 1500)):
            return
        if any(s not in self.ticks or not 0 <= (now-self.ticks[s][1]).total_seconds() <= self.account.freshness
               for s in map(wt_symbol, SYMBOLS)):
            return
        self.minute = minute
        market = self.daily(ctx, now.date())
        snap = self.account.snapshot(ctx.stra_get_date())
        state = self.journal.read()
        captured = datetime.fromtimestamp(snap['newest_ms']/1000, SHANGHAI)
        opened = dict(state.get('opened', {}))
        # 同组其他证券可以仍有未结单。首笔实际成交当日可查，先持久化再等待整组完成。
        for s in state.get('targets', {}).keys() - opened.keys():
            since = datetime.fromisoformat(state['submitted_at'])
            fills = [t for t in snap['fills'].get(s, []) if since.replace(microsecond=0) <= t <= captured]
            if fills:
                opened[s] = min(fills).isoformat()
        if opened != state.get('opened', {}):
            self.journal.save(dict(state, opened=opened))
        positions = actual(snap)
        if positions != state.get('targets', {}):
            raise ValueError('等待券商持仓达到上次目标')
        if positions.keys() - opened.keys():
            raise ValueError('缺少本轮持仓首笔成交，须核查原委托')
        if any(ctx.stra_get_position(wt_symbol(s)) != positions.get(s, 0) for s in SYMBOLS):
            raise ValueError('WT 策略持仓与券商实际持仓不一致')
        cutoff = self.clock()
        valid = datetime.fromtimestamp(snap['oldest_ms']/1000, SHANGHAI)+timedelta(seconds=self.account.freshness)
        cycles = []
        for s in SYMBOLS:
            source = _digest((s, positions.get(s, 0), snap['newest_ms']))
            if s in positions:
                cycles.append(PositionCycle(s, 'held', positions[s], source, _digest((s, opened[s])),
                                            datetime.fromisoformat(opened[s])))
            else:
                cycles.append(PositionCycle(s, 'flat', 0, source))
        active = {(c.symbol,c.cycle_id) for c in cycles if c.quantity}
        exits = tuple(CycleExit(e['symbol'], e['cycle_id'], datetime.fromisoformat(e['trade_date']).date(), e['path'])
                      for e in state.get('exits', []) if (e['symbol'], e['cycle_id']) in active)
        result = evaluate_current_view(RetainedInput(self.config, market.history, market.analysis, market.view,
            tuple(cycles), captured, valid, cutoff, exits)).to_dict()
        if not self.execution_enabled or result.get('source_allocation_date') is None:
            return
        at = self.clock()
        if at >= valid or at.replace(second=0,microsecond=0) != minute:
            return
        prices = {}
        for s in SYMBOLS:
            price, stamp = self.ticks[wt_symbol(s)]
            if not 0 <= (at-stamp).total_seconds() <= self.account.freshness:
                return
            prices[s] = price
        cap = min(Decimal(str(self.params['capital'])), snap['assets'])
        targets, cash = {}, Decimal(str(snap['cash']))
        weights = result['targets']
        allocation_key = _digest((weights, result['configuration_sha256'], self.params))
        desired = dict(state.get('desired', {})) if state.get('allocation_key') == allocation_key else {
            s: int(cap*Decimal(str(w)) // (100*prices[s]))*100 for s,w in weights.items()}

        for s, desired_qty in sorted(desired.items()):
            current, sellable = snap['positions'].get(s, (0,0))
            target = max(desired_qty, current-sellable)
            if target > current:
                fee = Decimal(str(self.params['fee_reserve']))
                lots = max(0, int(cash // (100*prices[s]+fee)))
                target = min(target, current+100*lots)
                if target > current:
                    cash -= (target-current)*prices[s]+((target-current)//100)*fee
            if target:
                targets[s] = target
        # 先登记绝对目标，掉电后只有持仓与 WT 缓存均已对齐才重新接管。
        self.journal.save(dict(targets=targets, desired=desired, allocation_key=allocation_key, submitted_at=at.isoformat(), opened={s: opened[s] for s in targets if s in opened},
                               exits=result['next_exits']))
        for s in SYMBOLS:
            if targets.get(s,0) != positions.get(s,0):
                ctx.stra_set_position(wt_symbol(s), targets.get(s,0), 'resonance_v1')
