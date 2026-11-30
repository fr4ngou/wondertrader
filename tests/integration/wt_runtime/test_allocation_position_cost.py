"""实成、内部划转、后到费用和离线回填沿同一成本规则。"""
from contextlib import closing
from decimal import Decimal as D
import sqlite3

import pytest

from guanheng_wt_runtime.account_allocation import (
    AccountAllocation, AccountSnapshot, CommonPrice, GroupBinding, OwnedPosition, PreparedCommand, _wire,
)
from guanheng_wt_runtime.allocation_cost import PositionCostView, PositionCosts
from guanheng_wt_runtime.allocation_cost_migration import rebuild_copy
from test_account_allocation import (
    CODE, NEXT, SHA, STAMP, bind, book, close, current_fee, deadline, fill, prepare, sell_fill, target, uid,
)


def cost(store, sid):
    return store.strategy_state(sid, deadline=deadline()).position_costs[CODE]


def buy_old(store, fee=None):
    _, group, command = prepare(store, 1000, 0, 1000, fee='30')
    actual = fill(command, 1000, fee=fee)
    store.apply_fill(actual, deadline=deadline())
    close(store, group, command, 'filled')
    store.observe_account(AccountSnapshot(2, NEXT, D('1900000'),
        (OwnedPosition(CODE, 1000, 1000),), SHA), deadline=deadline())
    return actual


def sell_old(store, quantity, target_shares, revision):
    target(store, 'old', target_shares, revision)
    plan = record_plan(store)
    group = uid()
    store.bind_group(plan, GroupBinding(group, CODE, 'sell', quantity, D('3'), D('5')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, quantity, D('3'))
    bind(store, command, deadline=deadline())
    store.apply_fill(sell_fill(command, quantity, price='3', fee='5'), deadline=deadline())
    close(store, group, command, 'filled')


def record_plan(store, prices=()):
    plan = uid()
    store.plan(plan, prices, deadline=deadline())
    return plan


def test_late_buy_fee_after_partial_sell_and_flat_restart(tmp_path):
    store, identity = book(tmp_path, old=0, sellable=0)
    original = buy_old(store)
    sell_old(store, 400, 600, 2)
    fees = current_fee(store, original, '10')
    assert store.apply_fee(fees, deadline=deadline())
    assert not store.apply_fee(fees, deadline=deadline())
    assert not store.apply_fill(original, deadline=deadline())
    assert cost(store, 'old') == PositionCostView('1206.000000000000', '2.010000', '391.00')

    sell_old(store, 600, 0, 3)
    assert cost(store, 'old') == PositionCostView('0.000000000000', None, '980.00')
    target(store, 'old', 200, 4)
    plan = record_plan(store)
    group = uid()
    store.bind_group(plan, GroupBinding(group, CODE, 'buy', 200, D('2'), D('5')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, 200, D('2'))
    bind(store, command, deadline=deadline())
    store.apply_fill(fill(command, 200, fee='5'), deadline=deadline())
    updated = current_fee(store, original, '12')
    assert store.apply_fee(updated, deadline=deadline())
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    assert reopened.view('old', deadline=deadline()).positions[0].quantity == 200
    assert cost(reopened, 'old') == PositionCostView('405.000000000000', '2.025000', '978.00')


def test_transfer_costs_conserve_cash_and_legacy_rebuild(tmp_path):
    store, identity = book(tmp_path, old=0, sellable=0)
    buy_old(store, fee='5')
    target(store, 'old', 600, 2)
    target(store, 'new', 400, 2)
    quote = CommonPrice(CODE, D('3'), STAMP, SHA, ('old', 'new'), True)
    plan = record_plan(store, (quote,))
    result = store.plan(plan, (quote,), deadline=deadline())
    assert result.internal_transfers[0]['amount_cents'] == 120000
    assert not result.orders
    assert cost(store, 'old') == PositionCostView('1203.000000000000', '2.005000', '398.00')
    assert cost(store, 'new') == PositionCostView('1200.000000000000', '3.000000', '0.00')

    # 模拟已有分账版本，真实成交、现金和划转原件保持完整。
    with closing(sqlite3.connect(store.path)) as db, db:
        original = db.execute("SELECT value,sha256 FROM asa_book").fetchone()
        db.execute("DELETE FROM asa_record WHERE kind IN ('position_cost','buy_cost_basis')")
    candidate = tmp_path/'candidate.sqlite'
    assert rebuild_copy(store.path, candidate)['positions_with_known_cost'] == 2
    with closing(sqlite3.connect(candidate)) as db:
        assert db.execute("SELECT value,sha256 FROM asa_book").fetchone() == original
        costs = PositionCosts(db, _wire)
        assert costs.view('old', CODE, 600).realized_pnl_cny == '398.00'
        assert costs.view('new', CODE, 400).average_cost_cny == '3.000000'


def test_legacy_unknown_cost_does_not_block_known_buyers_or_rolled_back_trade(tmp_path):
    store, _ = book(tmp_path)
    target(store, 'old', 9500)
    target(store, 'new', 500)
    record_plan(store, (CommonPrice(CODE, D('2'), STAMP, SHA, ('old','new'), True),))
    assert cost(store, 'old') == PositionCostView(None, None, None)
    assert cost(store, 'new').average_cost_cny == '2.000000'
    target(store, 'new', 600, 2)
    plan = record_plan(store)
    group = uid()
    store.bind_group(plan, GroupBinding(group, CODE, 'buy', 100, D('2'), D('5')), deadline=deadline())
    order = PreparedCommand(group, uid(), uid(), SHA, 100, D('2'))
    bind(store, order, deadline=deadline())
    actual = fill(order, 100, fee='5')

    def interrupted():
        assert store.apply_fill(actual, deadline=deadline())
        raise RuntimeError('interrupt')

    with pytest.raises(RuntimeError, match='interrupt'):
        store.project_broker_batch(interrupted, deadline=deadline())
    assert cost(store, 'new').remaining_cost_cny == '1000.000000000000'
    assert store.apply_fill(actual, deadline=deadline())
    assert cost(store, 'new').remaining_cost_cny == '1205.000000000000'
