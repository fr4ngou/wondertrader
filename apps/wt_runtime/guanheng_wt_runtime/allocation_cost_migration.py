"""在一致副本重建策略成本；原交易及账本余额只核对，不改写。"""
from argparse import ArgumentParser
from collections import Counter
from contextlib import closing
from pathlib import Path
import json
import sqlite3

from .account_allocation import AccountAllocation, _split, _wire
from .allocation_cost import PositionCosts
from .allocation_money import restore_money


POSITION_KINDS = ('position_cost', 'buy_cost_basis')


def rebuild(db):
    """调用者拥有离线数据库和事务。失败时保留原交易，撤销本次派生状态。"""
    revision, latest = AccountAllocation._load(db)
    source = db.execute("SELECT payload FROM asa_events WHERE identity='initialize'").fetchone()
    if source is None:
        raise ValueError('allocation_cost_opening_evidence_unavailable')
    starting = json.loads(source[0])['strategies']
    quantities, balances = {}, {}
    if set(starting) != set(latest['strategies']):
        raise ValueError('allocation_cost_strategy_coverage')
    db.execute("DELETE FROM asa_record WHERE kind IN (?, ?)", POSITION_KINDS)
    costs = PositionCosts(db, _wire)
    for sid, state in starting.items():
        balances[sid] = restore_money(state['cash'])
        quantities[sid] = Counter({symbol: p['quantity'] for symbol, p in state['positions'].items()})
        for symbol in latest['strategies'][sid]['universe']:
            costs.seed(sid, symbol, quantities[sid][symbol])

    def move(sid, symbol, delta, amount, *, fill_id=None, transfer_id=None, fee=0):
        before = quantities[sid][symbol]
        if before+delta < 0:
            raise ValueError('allocation_cost_event_order')
        costs.move(sid, symbol, before, delta, amount, fill_id=fill_id, transfer_id=transfer_id)
        quantities[sid][symbol] += delta
        balances[sid] += (-amount if delta > 0 else amount)-fee
        if fee:
            costs.fee_delta(sid, symbol, 'buy' if delta > 0 else 'sell', fill_id, fee)

    # 旧账经济事件是原交易事务内的追加记录。只在一致副本中沿其写入顺序重放；
    # rowid 不作为持久成本身份或运行中的续查游标。
    counts = Counter()
    for index, (identity,) in enumerate(db.execute(
            "SELECT identity FROM asa_events WHERE identity GLOB 'fill:*' OR identity GLOB 'plan:*' ORDER BY rowid"), 1):
        kind, key = identity.split(':', 1)
        if kind == 'fill':
            fill = latest['fills'].get(key)
            if fill is None:
                raise ValueError('allocation_cost_fill_evidence_unavailable')
            economics = fill['economics']
            side = 1 if economics['side'] == 'buy' else -1
            parts = [(part['strategy'], part['quantity']) for part in fill['allocations']]
            for part, fee in zip(fill['allocations'], _split(fill['fee'] or 0, parts)):
                move(part['strategy'], economics['symbol'], side*part['quantity'],
                     part['amount_cents'], fill_id=key, fee=fee)
            # 避免离线遍历复用缓存把整本原成交装进内存。
            latest['fills'].loaded.pop(key)
            latest['fills'].original.pop(key)
        else:
            plan = latest['plans'].get(key)
            if plan is None:
                raise ValueError('allocation_cost_plan_evidence_unavailable')
            for transfer in plan['transfers']:
                for who, sign in (('seller', -1), ('buyer', 1)):
                    move(transfer[who], transfer['symbol'], sign*transfer['quantity'],
                         transfer['amount_cents'], transfer_id=key)
                counts['transfers'] += 1
            latest['plans'].loaded.pop(key)
            latest['plans'].original.pop(key)
        counts[kind] += 1
        if index % 512 == 0:
            costs.save()
            costs = PositionCosts(db, _wire)
    costs.save()
    for event, record in (('fill', 'fills'), ('plan', 'plans')):
        if counts[event] != db.execute('SELECT count(*) FROM asa_record WHERE kind=?', (record,)).fetchone()[0]:
            raise ValueError('allocation_cost_event_coverage')
    held, known = 0, 0
    for sid, state in latest['strategies'].items():
        actual = Counter({symbol: row['quantity'] for symbol, row in state['positions'].items()})
        if actual != quantities[sid] or state['cash'] != balances[sid]:
            raise ValueError('allocation_cost_reconciliation')
        for symbol, shares in actual.items():
            if shares:
                held += 1
                known += costs.view(sid, symbol, shares).remaining_cost_cny is not None
    return dict(revision=revision, fills=counts['fill'], internal_transfers=counts['transfers'],
                held_positions=held, positions_with_known_cost=known)


def rebuild_copy(source, output):
    """从配置提供的 SQLite 原账只读备份，新文件使用独占创建。"""
    origin = Path(source).resolve(strict=True)
    target = Path(output).resolve()
    with target.open('xb'):
        pass
    try:
        with closing(sqlite3.connect(origin.as_uri()+'?mode=ro', uri=True)) as reader, closing(
                sqlite3.connect(target)) as candidate:
            reader.backup(candidate)
            with candidate:
                candidate.execute('BEGIN IMMEDIATE')
                result = rebuild(candidate)
                if candidate.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                    raise ValueError('allocation_cost_integrity')
    except BaseException:
        target.unlink(missing_ok=True)  # 仅清理由本次独占创建的失败副本。
        raise
    return result


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    print(_wire(rebuild_copy(args.source, args.output)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
