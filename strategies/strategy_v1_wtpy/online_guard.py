"""八 ETF 专用账户的启动对账和执行前核验。"""
from datetime import datetime, timedelta
from decimal import Decimal
import json
from dataclasses import dataclass

from guanheng_strategy_v1 import SYMBOLS
from strategy import SHANGHAI, wt_symbol


def actual(snapshot):
    positions = {s: q for s, (q, _) in snapshot['positions'].items() if q}
    if snapshot['working'] or positions.keys() - set(SYMBOLS):
        raise ValueError('需要专用账户，且原委托必须已终结')
    return positions


def check_recovery(folder, state, snapshot, *, check_pending=True):
    positions = actual(snapshot)
    expected = state.get('targets', {})
    if positions != expected:
        raise ValueError('券商实际持仓与上次目标不一致，请核对原委托')
    commands = folder/'commands.sqlite'
    if check_pending and commands.is_file():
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


@dataclass(frozen=True)
class ExecutionProof:
    state: dict
    positions: dict
    opened: dict
    captured: datetime
    valid: datetime
    asset_limit: Decimal
    cash_limit: Decimal
    sellable: dict


class ExecutionGuard:
    """专用账户的执行约束。WT 策略账不能证明外部委托已经终结。"""
    def __init__(self, account, *, calendar=None):
        self.account = account
        self.freshness = account.freshness
        self.calendar = calendar

    def closed_days(self, today):
        first = today - timedelta(days=365)
        calendar = (self.calendar(first, today) if self.calendar else
                    self.account.trading_days(first, today + timedelta(days=1)))
        if not calendar or calendar[-1] != today:
            raise ValueError('尚未取得今日沪深交易日历')
        return calendar[:-1]

    def reconcile(self, ctx, journal, heartbeat):
        snap = self.account.snapshot(ctx.stra_get_date())
        state = journal.read()
        captured = datetime.fromtimestamp(snap['newest_ms']/1000, SHANGHAI)
        opened = dict(state.get('opened', {}))
        # 同组其他证券可以仍有未结单。首笔实际成交当日可查，先持久化再等待整组完成。
        for s in state.get('targets', {}).keys() - opened.keys():
            since = datetime.fromisoformat(state['submitted_at'])
            fills = [t for t in snap['fills'].get(s, []) if since.replace(microsecond=0) <= t <= captured]
            if fills:
                opened[s] = min(fills).isoformat()
        if opened != state.get('opened', {}):
            if heartbeat and not heartbeat.allow_write():
                return
            journal.save(dict(state, opened=opened))
        positions = actual(snap)
        if positions != state.get('targets', {}):
            raise ValueError('等待券商持仓达到上次目标')
        if positions.keys() - opened.keys():
            raise ValueError('缺少本轮持仓首笔成交，须核查原委托')
        ledger = {s: ctx.stra_get_position(wt_symbol(s)) for s in SYMBOLS}
        if any(ledger[s] != positions.get(s, 0) for s in SYMBOLS):
            raise ValueError('WT 策略持仓与券商实际持仓不一致')
        valid = datetime.fromtimestamp(snap['oldest_ms']/1000, SHANGHAI)+timedelta(seconds=self.freshness)
        return ExecutionProof(state, {s: int(q) for s, q in ledger.items() if q}, opened, captured, valid,
                              snap['assets'], snap['cash'], {s: p[1] for s, p in snap['positions'].items()})
