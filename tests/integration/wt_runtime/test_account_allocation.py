"""ASA实际主调用链人工oracle；纯归属事实，不创建Host/Native或金融请求。"""
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D, ROUND_HALF_UP, localcontext
import sqlite3
import json
import os
from concurrent.futures import ThreadPoolExecutor
from time import monotonic
from uuid import uuid4

import pytest
import guanheng_wt_runtime.account_allocation as allocation_module

from guanheng_wt_runtime.account_allocation import (
    AccountAllocation, AccountSnapshot, AllocationError, BookIdentity, CommonPrice,
    FeeFact, FillFact, GroupBinding, OwnedPosition, PreparedCommand, StrategySeed,
    Target, TargetIntent, TerminalFact, WTChild, SellReservation, OpeningCycle,
)

CODE = 'SSE.ETF.510500'
SHA = 'a'*64
DAY, NEXT = '2026-11-06', '2026-11-09'
STAMP = '2026-11-06T07:00:00Z'


def bind(store, command, *, deadline, end=True):
    store.record_wt_child(WTChild(command.group_id, command.wt_order_id, command.quantity,
                                 command.limit_price_cny, SHA), deadline=deadline)
    result = store.bind_prepared(command, deadline=deadline)
    if end: store.record_group_end(command.group_id, 1, SHA, deadline=deadline)
    return result


def uid(): return str(uuid4())
def deadline(): return monotonic()+10


def book(root, *, old=10000, sellable=10000, old_cash='10000', new_cash='1000000', available='2000000', old_cycles=()):
    identity = BookIdentity(SHA, uid(), 'b'*64)
    store = AccountAllocation(root, identity, owner_check=lambda: None)
    snapshot = AccountSnapshot(1, DAY, D(available), (OwnedPosition(CODE, old, sellable),), SHA)
    seeds = (StrategySeed('old', '1.2.2', D(old_cash), (OwnedPosition(CODE, old, sellable),), 0, (CODE,), old_cycles),
             StrategySeed('new', '0.1.0a2', D(new_cash), (), 1, (CODE,)))
    store.initialize(seeds, D('0'), snapshot, deadline=deadline())
    return store, identity


def test_broker_higher_sellable_does_not_release_unsettled_strategy_lots(tmp_path):
    store, _ = book(tmp_path, old=1000, sellable=1000, old_cash='100000')
    # 券商收盘后先提高可卖；策略仍按既有T+1批次和原预留执行。
    _, group, command = prepare(store, 10000, 0, 9000)
    store.apply_fill(fill(command, 9000), deadline=deadline())
    close(store, group, command, 'filled')
    store.observe_account(AccountSnapshot(2, DAY, D('1981995'),
        (OwnedPosition(CODE, 10000, 10000),), SHA), deadline=deadline())
    assert pos(store, 'old').sellable == 1000
    store.observe_account(AccountSnapshot(3, NEXT, D('1981995'),
        (OwnedPosition(CODE, 10000, 10000),), SHA), deadline=deadline())
    assert pos(store, 'old').sellable == 10000


def test_broker_lower_sellable_still_requires_freeze_reconciliation(tmp_path):
    store, _ = book(tmp_path)
    with pytest.raises(AllocationError, match='account_sellable_mismatch'):
        store.observe_account(AccountSnapshot(2, DAY, D('2000000'),
            (OwnedPosition(CODE, 10000, 9000),), SHA), deadline=deadline())
    assert pos(store, 'old').sellable == 10000


def target(store, sid, quantity, revision=1, cap=None):
    store.record_targets(TargetIntent(uid(), sid, revision, (Target(CODE, quantity, cap),), SHA, STAMP), deadline=deadline())


def prepare(store, old, new, quantity, *, price='2', fee='5'):
    target(store, 'old', old); target(store, 'new', new)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    group = uid(); store.bind_group(plan, GroupBinding(group, CODE, 'buy', quantity, D(price), D(fee)), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, quantity, D(price))
    bind(store, command, deadline=deadline())
    return plan, group, command


def fill(command, quantity, *, price='2', fee='5', fill_id=None):
    return FillFact(fill_id or uid(), command.command_id, quantity, D(price),
                    (D(price)*quantity).quantize(D('.01'), rounding=ROUND_HALF_UP), None if fee is None else D(fee), DAY, NEXT, SHA, CODE, 'buy')


def view(store, sid): return store.view(sid, deadline=deadline())
def pos(store, sid): return next(p for p in view(store, sid).positions if p.symbol == CODE)


def close(store, group, command, state, filled=None):
    if filled is None: filled = command.quantity
    store.apply_terminal(TerminalFact(uid(), group, command.command_id, state, SHA, filled), deadline=deadline())
    store.apply_terminal(TerminalFact(uid(), group, None, 'group_closed', SHA), deadline=deadline())


def test_initial_old_inventory_new_zero_and_restart(tmp_path):
    store, identity = book(tmp_path)
    assert pos(store, 'old').quantity == 10000
    assert view(store, 'new').positions == ()
    assert view(store, 'new').cash_cny == D('1000000')
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    assert view(reopened, 'old') == view(store, 'old')


def test_wal_strategy_read_does_not_wait_for_writer_and_advances_after_commit(tmp_path):
    from threading import Event

    old, identity = book(tmp_path)
    _, _, command = prepare(old, 11000, 3000, 4000)
    store = AccountAllocation(tmp_path, identity, owner_check=lambda: None, require_existing=True, wal=True)
    try:
        before = store.view('old', deadline=deadline())
        actual = fill(command, 20, fee='0')
        changed, release = Event(), Event()

        def write():
            def project():
                assert store.apply_fill(actual, deadline=deadline())
                changed.set()
                assert release.wait(5)
            store.project_broker_batch(project, deadline=deadline())

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(write)
            try:
                assert changed.wait(5)
                # SQLite 的独立维护连接与未提交成交并发，沿生产的 PASSIVE 模式读取。
                with closing(sqlite3.connect(store.path, timeout=0)) as checkpoint:
                    busy, frames, copied = checkpoint.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
                    assert busy == 0 and frames >= copied >= 0
                observed = store.strategy_state('old', deadline=monotonic()+0.1)
                assert observed.strategy == before
                observed.opening_cycles.clear()
                assert store.strategy_state('old', deadline=deadline()).opening_cycles
                history = store.strategy_observation('old', deadline=monotonic()+0.1)
                assert history.strategy == before and history.fills == ()
            finally:
                release.set()
            writer.result(timeout=5)
        observed = store.strategy_state('old', deadline=deadline())
        assert observed.strategy.ledger_cash_cny == before.ledger_cash_cny - D('40')
        assert observed.strategy.positions[0].quantity == before.positions[0].quantity + 20
        assert len(store.strategy_observation('old', deadline=deadline()).fills) == 1
        with sqlite3.connect(store.path) as reader:
            assert reader.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
    finally:
        assert store.close(deadline())


def test_relocated_storage_must_contain_original_book(tmp_path):
    identity = BookIdentity(SHA, uid(), 'b'*64)
    store = AccountAllocation(tmp_path, identity, owner_check=lambda: None, require_existing=True)
    with pytest.raises(AllocationError, match='storage_invalid'):
        store.view('old', deadline=deadline())
    assert not store.path.exists()
    store.path.touch()
    with pytest.raises(AllocationError, match='storage_invalid'):
        store.view('old', deadline=deadline())
    assert store.path.stat().st_size == 0


def test_same_direction_partial_fill_fifo_and_one_fee(tmp_path):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 11000, 3000, 4000)
    store.apply_fill(fill(command, 1500), deadline=deadline())
    assert pos(store, 'old').quantity == 11000
    assert pos(store, 'new').quantity == 500
    assert view(store, 'old').cash_cny == D('7996.67')
    assert view(store, 'new').cash_cny == D('998998.33')
    assert view(store, 'old').ledger_cash_cny+view(store, 'new').ledger_cash_cny == D('1006995')


def test_opposed_targets_transfer_then_native_residual(tmp_path):
    store, _ = book(tmp_path)
    target(store, 'old', 9000); target(store, 'new', 1500)
    plan = uid()
    result = store.plan(plan, (CommonPrice(CODE, D('2'), STAMP, SHA, ('old', 'new'), True),), deadline=deadline())
    assert result.orders[0].quantity == 500
    assert result.internal_transfers[0]['quantity'] == 1000
    group = uid(); store.bind_group(plan, GroupBinding(group, CODE, 'buy', 500, D('2.02'), D('5')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, 500, D('2.02'))
    bind(store, command, deadline=deadline()); store.apply_fill(fill(command, 500, price='2.02'), deadline=deadline())
    close(store, group, command, 'filled')
    assert pos(store, 'old').quantity == 9000 and pos(store, 'new').quantity == 1500
    assert view(store, 'old').cash_cny == D('12000')
    assert view(store, 'new').cash_cny == D('996985')
    assert view(store, 'old').ledger_cash_cny+view(store, 'new').ledger_cash_cny == D('1008985')


def test_frozen_old_stock_does_not_become_internal_sellable(tmp_path):
    store, _ = book(tmp_path, sellable=0)
    target(store, 'old', 9000); target(store, 'new', 1000)
    blocked = store.plan(uid(), (CommonPrice(CODE, D('2'), STAMP, SHA, ('old', 'new'), True),), deadline=deadline())
    assert blocked.blocked_reasons == {CODE: 'internal_sellable_insufficient'}
    assert pos(store, 'old').quantity == 10000 and pos(store, 'old').sellable == 0
    assert view(store, 'new').cash_cny == D('1000000')


def test_target_change_late_fill_stays_original_plan_then_restart_idempotency(tmp_path):
    store, identity = book(tmp_path)
    _, group, command = prepare(store, 11000, 3000, 4000, fee='10')
    first = fill(command, 1500); store.apply_fill(first, deadline=deadline())
    target(store, 'new', 0, revision=2)
    assert store.plan(uid(), (), deadline=deadline()).blocked_symbols == (CODE,)
    late = fill(command, 300)
    store.apply_fill(late, deadline=deadline())
    close(store, group, command, 'cancelled', filled=1800)
    assert pos(store, 'new').quantity == 800
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    before = view(reopened, 'new'); reopened.apply_fill(late, deadline=deadline())
    assert view(reopened, 'new') == before


def test_unknown_fee_stays_unknown_until_original_fee_fact(tmp_path):
    store, _ = book(tmp_path)
    _, group, command = prepare(store, 10000, 100, 100)
    actual = fill(command, 100, fee=None)
    store.apply_fill(actual, deadline=deadline()); close(store, group, command, 'filled')
    assert view(store, 'new').cash_cny is None
    assert view(store, 'new').reserved_cash_cny == D('5')
    event = FeeFact(uid(), actual.fill_id, D('5'), SHA)
    store.apply_fee(event, deadline=deadline()); store.apply_fee(event, deadline=deadline())
    assert view(store, 'new').cash_cny == D('999795')
    assert view(store, 'new').reserved_cash_cny == 0


def test_closed_group_fee_reserve_survives_partial_fee_and_restart(tmp_path, monkeypatch):
    store, identity = book(tmp_path)
    _, group, command = prepare(store, 10000, 100, 100)
    first, second = (fill(command, 50, fee=None) for _ in range(2))
    for fact in (first, second):
        assert store.apply_fill(fact, deadline=deadline())
    close(store, group, command, 'filled')
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute('DROP TRIGGER asa_pending_fee_group_insert')
        db.execute('DROP TRIGGER asa_pending_fee_group_update')
        db.execute('DROP TABLE asa_pending_fee_group')
    original_items = allocation_module.Records.items

    def items(records, *, active_only=False):
        assert records.kind != 'fills'
        return original_items(records, active_only=active_only)

    monkeypatch.setattr(allocation_module.Records, 'items', items)
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None, require_existing=True)
    assert view(reopened, 'new').reserved_cash_cny == D('5')
    with reopened._transaction(deadline()) as db:
        _, state = reopened._load(db)
        state['fills'][first.fill_id]['fee'] = 100
        assert state['fills'].pending_fee_groups() == {group}
        state['fills'][second.fill_id]['fee'] = 100
        assert state['fills'].pending_fee_groups() == set()
    fact = FeeFact(uid(), first.fill_id, D('1'), SHA)
    reopened.apply_fee(fact, deadline=deadline())
    reopened.apply_fee(fact, deadline=deadline())
    assert view(reopened, 'new').reserved_cash_cny == D('4')
    reopened.apply_fee(FeeFact(uid(), second.fill_id, D('1'), SHA), deadline=deadline())
    assert view(reopened, 'new').reserved_cash_cny == 0


def test_reopening_rejects_fee_reserve_index_with_missing_group(tmp_path):
    store, identity = book(tmp_path)
    _, group, command = prepare(store, 10000, 100, 100)
    store.apply_fill(fill(command, 100, fee=None), deadline=deadline())
    close(store, group, command, 'filled')
    assert view(store, 'new').reserved_cash_cny == D('5')
    store.close(deadline())
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute('DELETE FROM asa_pending_fee_group WHERE group_id=?', (group,))

    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None, require_existing=True)
    with pytest.raises(AllocationError, match='storage_invalid'):
        view(reopened, 'new')


def test_principal_and_fee_precede_dispatch_and_failed_group_rolls_back(tmp_path):
    store, _ = book(tmp_path, new_cash='200')
    target(store, 'old', 10000); target(store, 'new', 100)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    assert store.preview_group(plan, CODE, 'buy', 100, D('2'), D('5'), deadline=deadline()).quantity == 0
    with pytest.raises(AllocationError, match='authorization_changed'):
        store.bind_group(plan, GroupBinding(uid(), CODE, 'buy', 100, D('2'), D('5')), deadline=deadline())
    assert view(store, 'new').reserved_cash_cny == 0
    with pytest.raises(AllocationError, match='command_unknown'):
        store.apply_fill(fill(PreparedCommand(uid(), uid(), uid(), SHA, 100, D('2')), 100), deadline=deadline())
    assert pos(store, 'new').quantity == 0


def test_original_prepared_identity_first_binding_then_lookup_only(tmp_path):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100)
    assert bind(store, command, deadline=deadline()).first_binding is False
    with pytest.raises(AllocationError, match='event_identity_conflict'):
        bind(store, replace(command, command_sha256='c'*64), deadline=deadline())
    assert view(store, 'new').reserved_cash_cny == D('205')


def test_child_allocations_are_fixed_before_out_of_order_fills(tmp_path):
    store, _ = book(tmp_path)
    target(store, 'old', 11000); target(store, 'new', 3000)
    plan = uid(); store.plan(plan, (), deadline=deadline()); group = uid()
    store.bind_group(plan, GroupBinding(group, CODE, 'buy', 4000, D('2'), D('10')), deadline=deadline())
    old_child = PreparedCommand(group, uid(), uid(), SHA, 1000, D('2'))
    new_child = PreparedCommand(group, uid(), uid(), SHA, 3000, D('2'))
    assert bind(store, old_child, deadline=deadline(), end=False).first_binding
    assert bind(store, new_child, deadline=deadline(), end=False).first_binding
    store.record_group_end(group, 2, SHA, deadline=deadline())
    store.apply_fill(fill(new_child, 500), deadline=deadline())
    assert pos(store, 'old').quantity == 10000 and pos(store, 'new').quantity == 500
    store.apply_fill(fill(old_child, 1000), deadline=deadline())
    assert pos(store, 'old').quantity == 11000 and pos(store, 'new').quantity == 500


def test_unknown_original_command_can_receive_actual_fill_without_releasing_reserve(tmp_path):
    store, _ = book(tmp_path)
    _, group, command = prepare(store, 10000, 100, 100)
    store.apply_terminal(TerminalFact(uid(), group, command.command_id, 'unknown', SHA), deadline=deadline())
    assert group in view(store, 'new').pending_groups
    assert view(store, 'new').reserved_cash_cny == D('205')
    store.apply_fill(fill(command, 100), deadline=deadline())
    close(store, group, command, 'filled')
    assert pos(store, 'new').quantity == 100 and view(store, 'new').reserved_cash_cny == 0


def test_order_terminal_arriving_before_trade_does_not_release_child(tmp_path):
    store, _ = book(tmp_path)
    _, group, command = prepare(store, 10000, 100, 100)
    terminal = TerminalFact(uid(), group, command.command_id, 'filled', SHA, 100)
    with pytest.raises(AllocationError, match='terminal_missing_fills'):
        store.apply_terminal(terminal, deadline=deadline())
    assert view(store, 'new').reserved_cash_cny == D('205')
    store.apply_fill(fill(command, 100), deadline=deadline())
    store.apply_terminal(terminal, deadline=deadline())
    store.apply_terminal(TerminalFact(uid(), group, None, 'group_closed', SHA), deadline=deadline())
    assert view(store, 'new').reserved_cash_cny == 0


@pytest.mark.parametrize('change,reason', [
    ({'side': 'sell'}, 'fill_scope_conflict'),
    ({'symbol': 'SZSE.ETF.159352'}, 'fill_scope_conflict'),
    ({'amount_cny': D('199')}, 'fill_amount'),
])
def test_bad_source_fact_retains_binding_and_original_cash(tmp_path, change, reason):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100)
    before = view(store, 'new')
    with pytest.raises(AllocationError, match=reason):
        store.apply_fill(replace(fill(command, 100), **change), deadline=deadline())
    assert view(store, 'new') == before


def test_complete_account_snapshot_and_next_day_settlement(tmp_path, monkeypatch):
    class Monday(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 9, 8, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(allocation_module, 'datetime', Monday)
    store, _ = book(tmp_path)
    _, group, command = prepare(store, 10000, 100, 100)
    store.apply_fill(fill(command, 100), deadline=deadline()); close(store, group, command, 'filled')
    friday = AccountSnapshot(2, DAY, D('1999795'), (OwnedPosition(CODE, 10100, 10000),), 'b'*64)
    store.observe_account(friday, deadline=deadline()); store.observe_account(friday, deadline=deadline())
    assert pos(store, 'new').sellable == 0
    monday = AccountSnapshot(3, NEXT, D('1999795'), (OwnedPosition(CODE, 10100, 10100),), 'c'*64)
    store.observe_account(monday, deadline=deadline())
    assert pos(store, 'new').sellable == 100
    with pytest.raises(AllocationError, match='account_position_mismatch'):
        store.observe_account(replace(monday, revision=4, positions=(OwnedPosition(CODE, 10200, 10100),)), deadline=deadline())
    assert pos(store, 'new').quantity == 100


def test_spent_account_available_is_not_reused_by_next_closed_plan(tmp_path):
    store, _ = book(tmp_path, old=0, sellable=0, old_cash='1000', new_cash='1000', available='1000')
    _, group, command = prepare(store, 500, 0, 500, fee='0')
    store.apply_fill(fill(command, 500, fee='0'), deadline=deadline()); close(store, group, command, 'filled')
    target(store, 'new', 500, revision=2)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    with pytest.raises(AllocationError, match='authorization_changed'):
        store.bind_group(plan, GroupBinding(uid(), CODE, 'buy', 500, D('2'), D('0')), deadline=deadline())


def test_per_share_cent_ceiling_covers_many_small_actual_fills(tmp_path):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100, price='2.005', fee='0')
    assert view(store, 'new').reserved_cash_cny == D('201')
    store.apply_fill(fill(command, 1, price='2.005', fee='0'), deadline=deadline())
    assert view(store, 'new').cash_cny == D('999997.99')
    assert view(store, 'new').reserved_cash_cny == D('198.99')


def test_worker_duplicate_prepared_is_serialized_and_once_only(tmp_path):
    store, _ = book(tmp_path)
    target(store, 'old', 10000); target(store, 'new', 100)
    plan = uid(); store.plan(plan, (), deadline=deadline()); group = uid()
    store.bind_group(plan, GroupBinding(group, CODE, 'buy', 100, D('2'), D('5')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, 100, D('2'))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: bind(store, command, deadline=deadline()).first_binding, range(2)))
    assert sorted(results) == [False, True]
    assert view(store, 'new').reserved_cash_cny == D('205')


def test_original_lease_exception_and_deadline_survive_without_state_reset(tmp_path):
    store, _ = book(tmp_path)
    stop = RuntimeError('original lease cancelled')
    def check(): raise stop
    store.owner_check = check
    with pytest.raises(RuntimeError) as caught: view(store, 'new')
    assert caught.value is stop
    store.owner_check = lambda: None
    with pytest.raises(TimeoutError): store.view('new', deadline=monotonic()-1)
    assert view(store, 'new').cash_cny == D('1000000')


def test_private_state_digest_and_financial_identity_conflicts_reject(tmp_path):
    store, identity = book(tmp_path)
    with pytest.raises(AllocationError, match='book_identity_conflict'):
        view(AccountAllocation(tmp_path, replace(identity, baseline_sha256='c'*64), owner_check=lambda: None), 'new')
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE asa_book SET value='{}' WHERE id=1")
    with pytest.raises(AllocationError, match='storage_invalid'): view(store, 'new')


def test_native_odd_share_sell_keeps_original_quantity_and_fee(tmp_path):
    store, _ = book(tmp_path, old=10113, sellable=10113)
    target(store, 'old', 10000); target(store, 'new', 0)
    plan = uid(); assert store.plan(plan, (), deadline=deadline()).orders[0].quantity == 113
    group = uid(); store.bind_group(plan, GroupBinding(group, CODE, 'sell', 113, D('2'), D('5')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, 113, D('2'))
    bind(store, command, deadline=deadline())
    actual = replace(fill(command, 113), side='sell', settlement_day=DAY)
    store.apply_fill(actual, deadline=deadline()); close(store, group, command, 'filled')
    assert pos(store, 'old').quantity == 10000 and pos(store, 'old').sellable == 10000
    assert view(store, 'old').cash_cny == D('10221')
    assert view(store, 'new').cash_cny == D('1000000')
    assert store.lookup_prepared(command.wt_order_id, deadline=deadline()) == command
    assert store.lookup_prepared(uid(), deadline=deadline()) is None


def test_confirmed_cancel_allows_original_wt_replacement_without_reassigning_fills(tmp_path):
    store, _ = book(tmp_path)
    plan, group, first = prepare(store, 11000, 1000, 2000, fee='10')
    store.apply_fill(fill(first, 1000), deadline=deadline())
    store.apply_terminal(TerminalFact(uid(), group, first.command_id, 'cancelled', SHA, 1000), deadline=deadline())
    successor = uid()
    store.bind_group(plan, GroupBinding(successor, CODE, 'buy', 1000, D('2'), D('5')), deadline=deadline())
    second = PreparedCommand(successor, uid(), uid(), SHA, 1000, D('2'))
    assert bind(store, second, deadline=deadline()).first_binding
    store.apply_fill(fill(second, 1000), deadline=deadline()); close(store, successor, second, 'filled')
    assert pos(store, 'old').quantity == 11000 and pos(store, 'new').quantity == 1000
    assert view(store, 'old').cash_cny == D('7995') and view(store, 'new').cash_cny == D('997995')
    assert store.lookup_prepared(first.wt_order_id, deadline=deadline()) == first


def test_low_decimal_context_does_not_round_cash_or_fill_gross(tmp_path):
    store, _ = book(tmp_path)
    _, group, command = prepare(store, 10000, 100, 100, price='2.005', fee='0')
    actual = fill(command, 100, price='2.005', fee='0')
    with localcontext() as context:
        context.prec = 4
        store.apply_fill(actual, deadline=deadline())
        assert view(store, 'new').cash_cny == D('999799.50')
    close(store, group, command, 'filled')


def test_old_exact_account_snapshot_does_not_erase_local_fill_cash_adjustment(tmp_path):
    store, _ = book(tmp_path, old=0, sellable=0, old_cash='1000', new_cash='1000', available='1000')
    _, group, command = prepare(store, 500, 0, 500, fee='0')
    store.apply_fill(fill(command, 500, fee='0'), deadline=deadline()); close(store, group, command, 'filled')
    store.observe_account(AccountSnapshot(1, DAY, D('1000'), (OwnedPosition(CODE, 0, 0),), SHA), deadline=deadline())
    target(store, 'new', 500, revision=2)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    with pytest.raises(AllocationError, match='authorization_changed'):
        store.bind_group(plan, GroupBinding(uid(), CODE, 'buy', 500, D('2'), D('0')), deadline=deadline())


def test_preview_skips_only_new_strategy_cap_and_keeps_old_fifo(tmp_path):
    store, _ = book(tmp_path)
    target(store, 'old', 10100); target(store, 'new', 200, cap=D('2'))
    plan = uid(); store.plan(plan, (), deadline=deadline())
    before = view(store, 'old')
    assert store.preview_group(plan, CODE, 'buy', 300, D('2.5'), D('5'), deadline=deadline()).quantity == 100
    assert store.preview_group(plan, CODE, 'buy', 300, D('2'), D('5'), deadline=deadline()).quantity == 300
    assert view(store, 'old') == before
    group = uid(); store.bind_group(plan, GroupBinding(group, CODE, 'buy', 100, D('2.5'), D('5')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, 100, D('2.5'))
    bind(store, command, deadline=deadline()); store.apply_fill(fill(command, 100, price='2.5'), deadline=deadline())
    assert pos(store, 'old').quantity == 10100 and pos(store, 'new').quantity == 0
    assert store.preview_group(plan, CODE, 'buy', 200, D('2.5'), D('5'), deadline=deadline()).quantity == 0


def test_preview_partial_account_cash_is_same_authority_as_binding(tmp_path):
    store, _ = book(tmp_path, available='500')
    target(store, 'old', 10100); target(store, 'new', 300)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    quote = store.preview_group(plan, CODE, 'buy', 400, D('2'), D('5'), deadline=deadline())
    assert quote.quantity == 200
    group = uid(); store.bind_group(plan, GroupBinding(group, CODE, 'buy', quote.quantity, D('2'), D('5')), deadline=deadline())
    assert view(store, 'old').reserved_cash_cny == D('205')
    assert view(store, 'new').reserved_cash_cny == D('205')
    assert store.preview_group(plan, CODE, 'buy', 200, D('2'), D('5'), deadline=deadline()).quantity == 0


def test_preview_price_changes_recheck_budget_before_dispatch(tmp_path):
    store, _ = book(tmp_path, new_cash='205')
    target(store, 'old', 10000); target(store, 'new', 100)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    assert store.preview_group(plan, CODE, 'buy', 100, D('2'), D('5'), deadline=deadline()).quantity == 100
    assert store.preview_group(plan, CODE, 'buy', 100, D('2.005'), D('5'), deadline=deadline()).quantity == 0
    with pytest.raises(AllocationError, match='authorization_changed'):
        store.bind_group(plan, GroupBinding(uid(), CODE, 'buy', 100, D('2.005'), D('5')), deadline=deadline())
    assert view(store, 'new').reserved_cash_cny == 0


def test_preview_sell_preserves_legal_odd_shares(tmp_path):
    store, _ = book(tmp_path, old=10113, sellable=10113)
    target(store, 'old', 10000); target(store, 'new', 0)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    assert store.preview_group(plan, CODE, 'sell', 113, D('2'), D('5'), deadline=deadline()).quantity == 113


def test_missing_original_fill_idempotency_record_cannot_apply_fill_twice(tmp_path):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 10000, 200, 200, fee='10')
    actual = fill(command, 100)
    store.apply_fill(actual, deadline=deadline())
    with sqlite3.connect(store.path) as db:
        db.execute('DELETE FROM asa_events WHERE identity=?', ('fill:'+actual.fill_id,))
    with pytest.raises(AllocationError, match='storage_invalid'):
        store.apply_fill(actual, deadline=deadline())
    assert pos(store, 'new').quantity == 100


def test_missing_plan_idempotency_record_cannot_rewrite_original_plan(tmp_path):
    store, _ = book(tmp_path)
    target(store, 'old', 10000); target(store, 'new', 100)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    with sqlite3.connect(store.path) as db:
        db.execute('DELETE FROM asa_events WHERE identity=?', ('plan:'+plan,))
    with pytest.raises(AllocationError, match='storage_invalid'):
        store.plan(plan, (), deadline=deadline())


@pytest.mark.parametrize('result', [False, True])
def test_owner_callback_must_follow_original_success_or_raise_contract(tmp_path, result):
    store, _ = book(tmp_path)
    store.owner_check = lambda: result
    with pytest.raises(AllocationError, match='owner_required'):
        view(store, 'new')


def test_future_account_day_cannot_unlock_t_plus_one_shares(tmp_path):
    store, _ = book(tmp_path)
    with pytest.raises(AllocationError, match='account_future_day'):
        store.observe_account(AccountSnapshot(2, '2099-01-01', D('2000000'),
                                             (OwnedPosition(CODE, 10000, 10000),), SHA), deadline=deadline())
    assert pos(store, 'old').sellable == 10000


def sell_setup(store, quantity=100, price='2', fee='5'):
    target(store, 'old', 0); target(store, 'new', 0)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    quote = store.preview_group(plan, CODE, 'sell', quantity, D(price), D(fee), deadline=deadline())
    assert quote.quantity == quantity
    group = uid(); store.bind_group(plan, GroupBinding(group, CODE, 'sell', quantity, D(price), D(fee)), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, quantity, D(price))
    bind(store, command, deadline=deadline())
    return plan, group, command


def sell_fill(command, quantity, *, price='2', fee=None):
    return replace(fill(command, quantity, price=price, fee=fee), side='sell', settlement_day=DAY)


@pytest.mark.parametrize('available', ['2000000', '0'])
def test_zero_cash_sell_uses_owned_inventory_not_commission_cash_gate(tmp_path, available):
    store, _ = book(tmp_path, old=100, sellable=100, old_cash='0', available=available)
    _, group, command = sell_setup(store)
    assert view(store, 'old').spendable_cash_cny == 0
    assert view(store, 'old').reserved_cash_cny == D('5')
    store.apply_fill(sell_fill(command, 100, fee='5'), deadline=deadline()); close(store, group, command, 'filled')
    assert pos(store, 'old').quantity == 0
    assert view(store, 'old').cash_cny == D('195')
    assert view(store, 'new').cash_cny == D('1000000')


def test_partial_sell_unknown_fee_then_actual_fee_signed_balance_and_later_proceeds(tmp_path):
    store, identity = book(tmp_path, old=100, sellable=100, old_cash='0')
    plan, group, command = sell_setup(store)
    actual = sell_fill(command, 1)
    store.apply_fill(actual, deadline=deadline())
    before = view(store, 'old')
    assert before.ledger_cash_cny == D('2') and before.cash_cny is None
    assert before.reserved_cash_cny == D('5') and before.spendable_cash_cny == 0
    assert pos(store, 'old').quantity == 99
    with pytest.raises(AllocationError, match='terminal_missing_fills'):
        store.apply_terminal(TerminalFact(uid(), group, command.command_id, 'cancelled', SHA, 100), deadline=deadline())
    close(store, group, command, 'cancelled', filled=1)
    fee = FeeFact(uid(), actual.fill_id, D('5'), SHA)
    store.apply_fee(fee, deadline=deadline()); store.apply_fee(fee, deadline=deadline())
    assert view(store, 'old').cash_cny == D('-3')
    assert view(store, 'old').ledger_cash_cny == D('-3') and view(store, 'old').spendable_cash_cny == 0
    assert view(store, 'new').cash_cny == D('1000000')
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    assert view(reopened, 'old') == view(store, 'old')
    target(store, 'old', 200, revision=2)
    wait = uid(); store.plan(wait, (), deadline=deadline())
    assert store.preview_group(wait, CODE, 'buy', 100, D('2'), D('5'), deadline=deadline()).quantity == 0
    target(store, 'new', 100, revision=2)
    independent = uid(); store.plan(independent, (), deadline=deadline())
    assert store.preview_group(independent, CODE, 'buy', 300, D('2'), D('5'), deadline=deadline()).quantity == 100
    independent_group = uid()
    store.bind_group(independent, GroupBinding(independent_group, CODE, 'buy', 100, D('2'), D('5')), deadline=deadline())
    assert view(store, 'new').cash_cny == D('1000000')
    assert view(store, 'old').cash_cny == D('-3')
    store.record_group_end(independent_group, 0, SHA, deadline=deadline())
    store.apply_terminal(TerminalFact(uid(), independent_group, None, 'not_called', SHA), deadline=deadline())
    target(store, 'old', 0, revision=3); target(store, 'new', 0, revision=3)
    continuation = uid(); store.plan(continuation, (), deadline=deadline())
    second_group = uid(); store.bind_group(continuation, GroupBinding(second_group, CODE, 'sell', 99, D('2'), D('0')), deadline=deadline())
    second = PreparedCommand(second_group, uid(), uid(), SHA, 99, D('2'))
    bind(store, second, deadline=deadline()); store.apply_fill(sell_fill(second, 99, fee='0'), deadline=deadline())
    close(store, second_group, second, 'filled')
    assert view(store, 'old').cash_cny == D('195') and pos(store, 'old').quantity == 0
    assert view(store, 'new').cash_cny == D('1000000')


def test_known_partial_sell_fee_does_not_round_negative_fraction_incorrectly(tmp_path):
    store, _ = book(tmp_path, old=100, sellable=100, old_cash='0')
    _, _, command = sell_setup(store, price='1.99')
    store.apply_fill(sell_fill(command, 1, price='1.99', fee='5'), deadline=deadline())
    assert view(store, 'old').cash_cny == D('-3.01')
    assert view(store, 'old').ledger_cash_cny == D('-3.01')
    assert view(store, 'old').spendable_cash_cny == 0
    assert view(store, 'new').cash_cny == D('1000000')


@pytest.mark.parametrize('already_prepared', [False, True])
def test_late_real_sell_fee_rechecks_buy_dispatch_and_never_loses_actual_trade(tmp_path, already_prepared):
    other = 'SZSE.ETF.159780'
    identity = BookIdentity(SHA, uid(), 'b'*64)
    store = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    store.initialize((StrategySeed('old', '1.2.2', D('205'), (OwnedPosition(CODE, 100, 100),), 0, (CODE, other)),
                      StrategySeed('new', '0.1.0a2', D('1000000'), (), 1, (CODE, other))), D('0'),
                     AccountSnapshot(1, DAY, D('2000000'), (OwnedPosition(CODE, 100, 100),), SHA), deadline=deadline())
    store.record_targets(TargetIntent(uid(), 'old', 1, (Target(CODE, 0), Target(other, 100)), SHA, STAMP), deadline=deadline())
    plan = uid(); store.plan(plan, (), deadline=deadline())
    buy_group, sell_group = uid(), uid()
    store.bind_group(plan, GroupBinding(buy_group, other, 'buy', 100, D('2'), D('5')), deadline=deadline())
    buy = PreparedCommand(buy_group, uid(), uid(), SHA, 100, D('2'))
    if already_prepared: bind(store, buy, deadline=deadline())
    else:
        store.record_wt_child(WTChild(buy_group, buy.wt_order_id, 100, D('2'), SHA), deadline=deadline())
        store.record_group_end(buy_group, 1, SHA, deadline=deadline())
    store.bind_group(plan, GroupBinding(sell_group, CODE, 'sell', 100, D('2'), D('5')), deadline=deadline())
    sell = PreparedCommand(sell_group, uid(), uid(), SHA, 100, D('2'))
    bind(store, sell, deadline=deadline()); store.apply_fill(sell_fill(sell, 1, fee='5'), deadline=deadline())
    assert view(store, 'old').ledger_cash_cny == D('202')
    if already_prepared:
        store.apply_fill(replace(fill(buy, 100), symbol=other), deadline=deadline())
        assert view(store, 'old').cash_cny == D('-3')
        assert next(p for p in view(store, 'old').positions if p.symbol == other).quantity == 100
    else:
        with pytest.raises(AllocationError, match='strategy_cash_insufficient'):
            bind(store, buy, deadline=deadline())
        assert store.lookup_prepared(buy.wt_order_id, deadline=deadline()) is None
    assert view(store, 'new').cash_cny == D('1000000')


@pytest.mark.parametrize('accepted', [0, 1])
def test_delegate_end_waits_original_wt_child_without_prepared_until_proven_not_called(tmp_path, accepted):
    store, _ = book(tmp_path)
    target(store, 'old', 10000); target(store, 'new', 100)
    plan = uid(); store.plan(plan, (), deadline=deadline()); group = uid()
    store.bind_group(plan, GroupBinding(group, CODE, 'buy', 100, D('2'), D('5')), deadline=deadline())
    child = WTChild(group, uid(), 100, D('2'), SHA)
    store.record_wt_child(child, deadline=deadline()); store.record_group_end(group, accepted, SHA, deadline=deadline())
    assert group in view(store, 'new').pending_groups and view(store, 'new').reserved_cash_cny == D('205')
    with pytest.raises(AllocationError, match='group_unresolved'):
        store.apply_terminal(TerminalFact(uid(), group, None, 'group_closed', SHA), deadline=deadline())
    raw = b'{"dispatch_not_entered":true,"command_id":null}'
    event = store.receive_event('native-not-sent', '11', raw, None, deadline=deadline())
    assert event.source_sha256 is None and not event.applied
    store.record_child_not_called(group, child.wt_order_id, event.payload_sha256, deadline=deadline())
    store.mark_event_applied(event.event_id, deadline=deadline())
    assert not view(store, 'new').pending_groups and view(store, 'new').reserved_cash_cny == 0
    assert store.pending_events(deadline=deadline()) == ()


def test_original_callback_chain_multi_proof_cycle_inbox_replay_and_terminal_reobservation(tmp_path):
    store, identity = book(tmp_path, new_cash='1006')
    assert store.current_targets(deadline=deadline()) == {'old': None, 'new': None}
    target(store, 'old', 10000); target(store, 'new', 200)
    plan = uid(); store.plan(plan, (), deadline=deadline())
    assert store.current_targets(deadline=deadline())['new'].targets == (Target(CODE, 200),)
    assert store.preview_group(plan, CODE, 'buy', 200, D('10.01'), D('5'), deadline=deadline()).quantity == 100
    group = uid(); store.bind_group(plan, GroupBinding(group, CODE, 'buy', 100, D('10.01'), D('5')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, 100, D('10.01'))
    store.record_wt_child(WTChild(group, command.wt_order_id, 100, D('10.01'), SHA), deadline=deadline())
    store.record_group_end(group, 1, SHA, deadline=deadline())
    assert group in view(store, 'new').pending_groups
    store.bind_prepared(command, deadline=deadline())
    first = fill(command, 20, price='10.01', fee=None, fill_id='nqh1-original-trade')
    store.apply_fill(first, deadline=deadline())
    before = store.strategy_observation('new', deadline=deadline())
    assert before.strategy.ledger_cash_cny == D('805.80') and before.strategy.reserved_cash_cny == D('805.80')
    assert before.opening_cycles[CODE].opened_at is None and before.opening_cycles[CODE].status == 'unknown'
    richer = replace(first, source_sha256='b'*64, executed_at='2026-11-06T07:00:01Z')
    store.apply_fill(richer, deadline=deadline()); store.apply_fill(richer, deadline=deadline())
    after = store.strategy_observation('new', deadline=deadline())
    assert after.strategy.ledger_cash_cny == before.strategy.ledger_cash_cny and pos(store, 'new').quantity == 20
    assert after.opening_cycles[CODE].cycle_id == before.opening_cycles[CODE].cycle_id
    assert after.opening_cycles[CODE].opened_at == '2026-11-06T07:00:01+00:00'
    assert after.opening_cycles[CODE].source_sha256 == 'b'*64
    terminal = TerminalFact(uid(), group, command.command_id, 'filled', 'c'*64, 100)
    raw = json.dumps({'command_id':command.command_id,'filled_quantity':100}).encode()
    store.receive_event('source-order-first', '9', raw, 'c'*64, deadline=deadline())
    with pytest.raises(AllocationError, match='terminal_missing_fills'):
        store.apply_terminal(terminal, deadline=deadline())
    store.mark_event_failed('source-order-first', 'terminal_missing_fills', deadline=deadline())
    assert store.pending_events(deadline=deadline())[0].raw_json == raw
    second = replace(fill(command, 80, price='10.01', fee=None), executed_at='2026-11-06T07:00:02Z')
    store.apply_fill(second, deadline=deadline()); store.apply_terminal(terminal, deadline=deadline())
    store.mark_event_applied('source-order-first', deadline=deadline())
    assert not view(store, 'new').pending_groups and pos(store, 'new').quantity == 100
    store.apply_terminal(replace(terminal, event_id=uid(), source_sha256='d'*64), deadline=deadline())
    store.apply_terminal(TerminalFact(uid(), group, command.command_id, 'unknown', 'e'*64), deadline=deadline())
    store.apply_fill(replace(richer, source_sha256='f'*64), deadline=deadline())
    assert pos(store, 'new').quantity == 100
    store.apply_fee(FeeFact(uid(), first.fill_id, D('5'), SHA), deadline=deadline())
    store.apply_fee(FeeFact(uid(), second.fill_id, D('0'), SHA), deadline=deadline())
    assert view(store, 'new').cash_cny == 0 and view(store, 'old').cash_cny == D('10000')
    conflict = replace(richer, quantity=21, amount_cny=D('210.21'))
    for _ in range(2):
        with pytest.raises(AllocationError, match='fill_economic_conflict'):
            store.apply_fill(conflict, deadline=deadline())
    bad_terminal = replace(terminal, event_id=uid(), state='cancelled')
    for _ in range(2):
        with pytest.raises(AllocationError, match='terminal_economic_conflict'):
            store.apply_terminal(bad_terminal, deadline=deadline())
    with sqlite3.connect(store.path) as db:
        assert db.execute('SELECT COUNT(*) FROM asa_conflicts').fetchone()[0] == 2
        stored = json.loads(db.execute("SELECT payload FROM asa_record WHERE kind='fills' AND id=?", (first.fill_id,)).fetchone()[0])
        proofs = db.execute("SELECT proof_id FROM asa_source_proof WHERE kind='fills' AND id=? ORDER BY rowid",
                            (first.fill_id,)).fetchall()
    assert stored['source_sha256'] == SHA
    assert [row[0] for row in proofs] == [SHA,'b'*64,'f'*64]
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    assert reopened.strategy_observation('new', deadline=deadline()) == store.strategy_observation('new', deadline=deadline())


def test_source_pending_sell_freeze_requires_original_order_proof(tmp_path):
    store, _ = book(tmp_path, old=100, sellable=100)
    _, group, command = sell_setup(store)
    snapshot = AccountSnapshot(2, DAY, D('2000000'), (OwnedPosition(CODE,100,0),), 'b'*64)
    with pytest.raises(AllocationError, match='account_sellable_mismatch'):
        store.observe_account(snapshot, deadline=deadline())
    qualified = replace(snapshot, sell_reservations=(SellReservation(command.command_id,100,'c'*64),))
    store.observe_account(qualified, deadline=deadline())
    assert pos(store, 'old').quantity == 100 and pos(store, 'old').sellable == 0
    assert store.strategy_observation('old', deadline=deadline()).account_revision == 2
    with pytest.raises(AllocationError, match='account_freeze_unbound'):
        store.observe_account(replace(qualified, revision=3, sell_reservations=(SellReservation(uid(),100,SHA),)), deadline=deadline())
    actual = sell_fill(command,20,fee='0'); store.apply_fill(actual, deadline=deadline())
    store.observe_account(AccountSnapshot(3,DAY,D('2000040'),(OwnedPosition(CODE,80,0),),'d'*64,
        (SellReservation(command.command_id,80,'e'*64),)),deadline=deadline())
    assert pos(store, 'old').quantity == 80 and pos(store,'old').sellable == 0
    close(store,group,command,'cancelled',filled=20)
    store.observe_account(AccountSnapshot(4,DAY,D('2000040'),(OwnedPosition(CODE,80,80),),'f'*64),deadline=deadline())
    assert pos(store,'old').sellable == 80


def two_symbol_book(root, *, new_cash='1000000', sellable=100):
    other='SZSE.ETF.159780'; identity=BookIdentity(SHA,uid(),'b'*64)
    store=AccountAllocation(root,identity,owner_check=lambda:None)
    store.initialize((StrategySeed('old','1',D('10000'),(OwnedPosition(CODE,100,sellable),),0,(CODE,other)),
        StrategySeed('new','2',D(new_cash),(),1,(CODE,other))),D('0'),
        AccountSnapshot(1,DAY,D('2000000'),(OwnedPosition(CODE,100,sellable),),SHA),deadline=deadline())
    return store,other


def complete_target(store,sid,other,first,second,revision=1,cap=None):
    store.record_targets(TargetIntent(uid(),sid,revision,(Target(CODE,first,cap),Target(other,second)),SHA,STAMP),deadline=deadline())


def test_pending_symbol_keeps_original_responsibility_without_blocking_other_symbol(tmp_path):
    store,other=two_symbol_book(tmp_path)
    complete_target(store,'old',other,100,0);complete_target(store,'new',other,100,0)
    first=uid();store.plan(first,(),deadline=deadline());group=uid()
    store.bind_group(first,GroupBinding(group,CODE,'buy',100,D('2'),D('5')),deadline=deadline())
    command=PreparedCommand(group,uid(),uid(),SHA,100,D('2'));bind(store,command,deadline=deadline())
    complete_target(store,'new',other,100,100,revision=2)
    later=uid();plan=store.plan(later,(),deadline=deadline())
    assert plan.blocked_reasons=={CODE:'pending_group'} and plan.orders[0].symbol==other
    assert store.preview_group(later,other,'buy',100,D('2'),D('5'),deadline=deadline()).quantity==100
    store.apply_fill(fill(command,20,fee='0'),deadline=deadline())
    assert pos(store,'new').quantity==20 and group in view(store,'new').pending_groups


@pytest.mark.parametrize('mode,reason',[('missing','common_price_unqualified'),('cash','strategy_cash_insufficient'),
    ('frozen','internal_sellable_insufficient'),('cap','internal_price_cap'),('future','clock_invalid')])
def test_unqualified_opposing_symbol_waits_while_independent_symbol_continues(tmp_path,mode,reason):
    store,other=two_symbol_book(tmp_path,new_cash='50' if mode=='cash' else '1000000',sellable=0 if mode=='frozen' else 100)
    complete_target(store,'old',other,0,100);complete_target(store,'new',other,100,0,cap=D('1') if mode=='cap' else None)
    prices=() if mode=='missing' else (CommonPrice(CODE,D('2'),'2099-01-01T00:00:00Z'if mode=='future'else STAMP,SHA,('old','new'),True),)
    plan_id=uid();result=store.plan(plan_id,prices,deadline=deadline())
    assert result.blocked_reasons=={CODE:reason} and result.internal_transfers==()
    assert result.orders[0].symbol==other and result.orders[0].quantity==100
    assert pos(store,'old').quantity==100 and pos(store,'new').quantity==0
    assert store.preview_group(plan_id,other,'buy',100,D('2'),D('5'),deadline=deadline()).quantity==100


def four_strategy_book(root, *, other_owns=0, unallocated=0):
    other = 'SZSE.ETF.159780'
    identity = BookIdentity(SHA, uid(), 'b'*64)
    store = AccountAllocation(root, identity, owner_check=lambda: None)
    owned = (OwnedPosition(CODE, other_owns, other_owns),) if other_owns else ()
    universe = (CODE, other)
    seeds = (
        StrategySeed('old', '1', D('100'), (OwnedPosition(CODE, 100, 100),), 0, universe),
        StrategySeed('alpha', '1', D('405'), (), 1, universe),
        StrategySeed('beta', '1', D('205'), owned, 2, universe),
        StrategySeed('gamma', '1', D('1000'), (), 3, universe),
    )
    total = 100+other_owns+unallocated
    snapshot = AccountSnapshot(1, DAY, D('2000'), (OwnedPosition(CODE, total, total),), SHA)
    store.initialize(seeds, D('0'), snapshot, deadline=deadline())
    return store, identity, snapshot, other


def test_four_strategies_stale_previews_cannot_reuse_reserved_cash(tmp_path):
    store, _, snapshot, other = four_strategy_book(tmp_path)
    store.observe_account(replace(snapshot, revision=2, available_cny=D('610')), deadline=deadline())
    complete_target(store, 'old', other, 100, 0)
    complete_target(store, 'alpha', other, 200, 100)
    complete_target(store, 'beta', other, 100, 0)
    complete_target(store, 'gamma', other, 0, 200)
    plan = uid()
    store.plan(plan, (), execution_targets={CODE: 400, other: 300}, deadline=deadline())
    alpha_group = GroupBinding(uid(), CODE, 'buy', 200, D('2'), D('5'))
    stale_group = GroupBinding(uid(), other, 'buy', 200, D('2'), D('5'))
    for group in (alpha_group, stale_group):
        assert store.preview_group(plan, group.symbol, 'buy', group.quantity, group.limit_price_cny,
                                   group.fee_bound_cny, deadline=deadline()).quantity == 200
    store.bind_group(plan, alpha_group, deadline=deadline())
    with pytest.raises(AllocationError, match='authorization_changed'):
        store.bind_group(plan, stale_group, deadline=deadline())
    assert view(store, 'gamma').reserved_cash_cny == 0
    fresh = replace(stale_group, quantity=100)
    assert store.preview_group(plan, other, 'buy', 200, D('2'), D('5'), deadline=deadline()).quantity == 100
    store.bind_group(plan, fresh, deadline=deadline())
    assert view(store, 'alpha').reserved_cash_cny == D('405')
    assert view(store, 'alpha').spendable_cash_cny == 0
    assert view(store, 'beta').spendable_cash_cny == D('205')
    assert view(store, 'gamma').reserved_cash_cny == D('205')
    assert store.preview_group(plan, CODE, 'buy', 100, D('2'), D('5'), deadline=deadline()).quantity == 0
    assert pos(store, 'old').quantity == 100


def test_four_strategies_wt_risk_sell_never_consumes_unallocated_shares(tmp_path):
    store, _, _, other = four_strategy_book(tmp_path, other_owns=100, unallocated=50)
    complete_target(store, 'old', other, 0, 0)
    complete_target(store, 'alpha', other, 100, 0)
    complete_target(store, 'beta', other, 100, 0)
    complete_target(store, 'gamma', other, 0, 0)
    # 缺共同价时保留双方原归属，原生账户净差为零。
    flat = store.plan(uid(), (), execution_targets={CODE: 250}, deadline=deadline())
    assert flat.orders == () and flat.internal_transfers == ()
    assert pos(store, 'old').quantity == 100 and view(store, 'alpha').positions == ()
    # WT风控将账户目标缩为100，按旧退出与次一实际持有者分配150份。
    plan, group = uid(), uid()
    reduced = store.plan(plan, (), execution_targets={CODE: 100}, deadline=deadline())
    assert reduced.orders[0].quantity == 150 and reduced.internal_transfers == ()
    assert store.preview_group(plan, CODE, 'sell', 250, D('2'), D('0'), deadline=deadline()).quantity == 150
    store.bind_group(plan, GroupBinding(group, CODE, 'sell', 150, D('2'), D('0')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, 150, D('2'))
    bind(store, command, deadline=deadline())
    store.apply_fill(replace(fill(command, 150, fee='0'), side='sell'), deadline=deadline())
    close(store, group, command, 'filled')
    assert pos(store, 'old').quantity == 0
    assert pos(store, 'beta').quantity == 50
    assert view(store, 'alpha').positions == () and view(store, 'gamma').positions == ()
    remainder = uid()
    store.plan(remainder, (), execution_targets={CODE: 0}, deadline=deadline())
    assert store.preview_group(remainder, CODE, 'sell', 100, D('2'), D('0'), deadline=deadline()).quantity == 50


def test_four_strategies_restart_retains_unknown_order_and_late_fill_owner(tmp_path):
    store, identity, _, other = four_strategy_book(tmp_path)
    complete_target(store, 'old', other, 100, 0)
    complete_target(store, 'alpha', other, 100, 0)
    complete_target(store, 'beta', other, 0, 0)
    complete_target(store, 'gamma', other, 0, 0)
    plan, group = uid(), uid()
    store.plan(plan, (), execution_targets={CODE: 200, other: 0}, deadline=deadline())
    store.bind_group(plan, GroupBinding(group, CODE, 'buy', 100, D('2'), D('5')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, 100, D('2'))
    bind(store, command, deadline=deadline())
    store.apply_terminal(TerminalFact(uid(), group, command.command_id, 'unknown', SHA), deadline=deadline())
    complete_target(store, 'alpha', other, 0, 0, revision=2)
    complete_target(store, 'beta', other, 100, 0, revision=2)
    complete_target(store, 'gamma', other, 0, 100, revision=2)

    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    assert reopened.lookup_prepared(command.wt_order_id, deadline=deadline()).command_id == command.command_id
    assert view(reopened, 'alpha').reserved_cash_cny == D('205')
    next_plan = uid()
    pending = reopened.plan(next_plan, (), execution_targets={CODE: 200, other: 100}, deadline=deadline())
    assert pending.blocked_reasons == {CODE: 'pending_group'}
    assert reopened.preview_group(next_plan, CODE, 'buy', 100, D('2'), D('5'), deadline=deadline()).quantity == 0
    assert reopened.preview_group(next_plan, other, 'buy', 100, D('2'), D('5'), deadline=deadline()).quantity == 100

    late = fill(command, 100)
    reopened.apply_fill(late, deadline=deadline())
    close(reopened, group, command, 'filled')
    reopened.apply_fill(late, deadline=deadline())
    assert pos(reopened, 'alpha').quantity == 100
    assert view(reopened, 'alpha').ledger_cash_cny == D('200')
    assert view(reopened, 'alpha').reserved_cash_cny == 0
    assert view(reopened, 'beta').positions == ()
    assert view(reopened, 'gamma').ledger_cash_cny == D('1000')
    assert pos(reopened, 'old').quantity == 100


def test_opposite_native_targets_wait_for_original_sell_before_replanning(tmp_path):
    store, identity = book(tmp_path, old=191800, sellable=191800, old_cash='121.78', new_cash='200000')
    target(store, 'old', 161800)
    target(store, 'new', 0)
    initial, group = uid(), uid()
    store.plan(initial, (), execution_targets={CODE:161800}, deadline=deadline())
    store.bind_group(initial, GroupBinding(group, CODE, 'sell', 6500, D('2.94'), D('0')), deadline=deadline())
    command = PreparedCommand(group, uid(), uid(), SHA, 6500, D('2.94'))
    bind(store, command, deadline=deadline())
    target(store, 'old', 138300, revision=2)
    target(store, 'new', 53500, revision=2)
    quote = CommonPrice(CODE, D('2.94'), STAMP, SHA, ('old','new'), True)
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    plan = reopened.plan(uid(), (quote,), execution_targets={CODE:191800}, deadline=deadline())
    assert plan.orders == () and plan.internal_transfers == ()
    assert plan.blocked_reasons == {CODE:'internal_pending_group'}
    assert reopened.lookup_prepared(command.wt_order_id, deadline=deadline()).command_id == command.command_id

    live_fill = replace(fill(command, 6500, price='2.94', fee='0'), side='sell')
    reopened.apply_fill(live_fill, deadline=deadline())
    close(reopened, group, command, 'filled')
    plan = reopened.plan(uid(), (quote,), execution_targets={CODE:191800}, deadline=deadline())
    assert plan.internal_transfers[0]['quantity'] == 47000
    assert plan.orders[0].side == 'buy' and plan.orders[0].quantity == 6500
    assert pos(reopened, 'old').quantity == 138300
    assert pos(reopened, 'new').quantity == 47000
    assert view(reopened, 'old').ledger_cash_cny == D('157411.78')
    assert view(reopened, 'new').ledger_cash_cny == D('61820')
    again = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    again.apply_fill(live_fill, deadline=deadline())
    duplicate = again.plan(uid(), (quote,), execution_targets={CODE:191800}, deadline=deadline())
    assert not duplicate.internal_transfers
    assert view(again, 'new').ledger_cash_cny == D('61820')

def test_explicit_seed_cycle_internal_transfer_and_real_flat_clear(tmp_path):
    seed=OpeningCycle(CODE,'legacy-original-cycle','2026-10-30T07:00:00Z','b'*64,'initial_inventory')
    store,_=book(tmp_path,old=100,sellable=100,old_cash='0',old_cycles=(seed,))
    assert store.strategy_observation('old',deadline=deadline()).opening_cycles[CODE]==seed
    assert store.strategy_observation('new',deadline=deadline()).opening_cycles[CODE] is None
    target(store,'old',0);target(store,'new',100)
    plan=uid();store.plan(plan,(CommonPrice(CODE,D('2'),STAMP,SHA,('old','new'),True),),deadline=deadline())
    assert store.strategy_observation('old',deadline=deadline()).opening_cycles[CODE] is None
    cycle=store.strategy_observation('new',deadline=deadline()).opening_cycles[CODE]
    assert cycle.cycle_id!='legacy-original-cycle' and cycle.opened_at=='2026-11-06T07:00:00+00:00'
    target(store,'new',0,revision=2);plan2=uid();store.plan(plan2,(),deadline=deadline());group=uid()
    store.bind_group(plan2,GroupBinding(group,CODE,'sell',100,D('2'),D('5')),deadline=deadline())
    command=PreparedCommand(group,uid(),uid(),SHA,100,D('2'));bind(store,command,deadline=deadline())
    store.apply_fill(sell_fill(command,100,fee='5'),deadline=deadline())
    assert store.strategy_observation('new',deadline=deadline()).opening_cycles[CODE] is None


@pytest.mark.parametrize('raw',[b'{"a":1,"a":2}',b'{"a":NaN}',b'{"a":1e309}',b'\xff'])
def test_event_inbox_preserves_strict_original_json_boundary(tmp_path,raw):
    store,_=book(tmp_path)
    with pytest.raises(AllocationError,match='event_json_invalid'):
        store.receive_event('bad-source','8',raw,SHA,deadline=deadline())
    assert store.pending_events(deadline=deadline())==()

def test_migrate_v2_and_reopen_with_concurrent_same_fill(tmp_path):
    from guanheng_wt_runtime.allocation_records import digest
    from guanheng_wt_runtime.account_allocation import _wire

    store, identity = book(tmp_path)
    _, _, command = prepare(store, 11000, 3000, 4000)
    fact = fill(command, 20, fee='0')
    with sqlite3.connect(store.path) as db:
        core = json.loads(db.execute('SELECT value FROM asa_book WHERE id=1').fetchone()[0])
        for kind in ('plans', 'groups', 'children', 'commands', 'fills'):
            core[kind] = dict((key, json.loads(raw)) for key, raw in db.execute(
                'SELECT id,payload FROM asa_record WHERE kind=?', (kind,)))
        raw = _wire(core)
        db.execute('UPDATE asa_book SET value=?,sha256=? WHERE id=1', (raw, digest(raw)))
        db.execute("UPDATE asa_identity SET value=replace(value, 'asa-book.v4', 'asa-book.v2')")
        db.execute('DROP TABLE asa_source_proof')
        db.execute('DROP TRIGGER asa_fill_strategy_insert')
        db.execute('DROP TRIGGER asa_fill_strategy_fee')
        db.execute('DROP TABLE asa_fill_strategy')
        db.execute('DROP TRIGGER asa_pending_fee_group_insert')
        db.execute('DROP TRIGGER asa_pending_fee_group_update')
        db.execute('DROP TABLE asa_pending_fee_group')
        db.execute('DROP TABLE asa_record')

    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: reopened.apply_fill(fact, deadline=deadline()), range(12))) == 1
    successor = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    assert successor.apply_fill(fact, deadline=deadline()) is False
    assert pos(successor, 'old').quantity == 10020
    assert successor.lookup_prepared(command.wt_order_id, deadline=deadline()) == command


@pytest.mark.parametrize('phase', ['before_commit', 'after_commit', 'after_checkpoint'])
def test_process_exit_while_projecting_or_after_commit_replays_original_once(tmp_path, phase):
    from pathlib import Path
    import subprocess
    import sys

    store, identity = book(tmp_path)
    _, _, command = prepare(store, 11000, 3000, 4000)
    actual = fill(command, 20, fee='0')
    event_id = uid()
    raw = json.dumps({'user_tag': command.wt_order_id}).encode()
    store.receive_broker_event(event_id, '8', raw, SHA, command.wt_order_id, deadline=deadline())
    before = view(store, 'old')
    from guanheng_wt_runtime.private_storage import native_output_lease

    # 子进程持原生输出租约，分别在提交前、提交后和已合并 WAL 后直接退出。
    script = """
import os, sqlite3, sys
from contextlib import closing, nullcontext
from decimal import Decimal
from pathlib import Path
from time import monotonic
from guanheng_wt_runtime.account_allocation import AccountAllocation, BookIdentity, FillFact
from guanheng_wt_runtime.private_storage import native_output_lease
root, scope, book_id, baseline, fill_id, cmd, quantity, price, amount, fee, day, settlement, sha, symbol, side, event_id, phase = sys.argv[1:]
fact = FillFact(fill_id, cmd, int(quantity), Decimal(price), Decimal(amount), Decimal(fee), day, settlement, sha, symbol, side)
d = monotonic() + 10
def project():
    book.apply_fill(fact, deadline=d)
    book.mark_event_applied(event_id, deadline=d)
    if phase == 'before_commit':
        os._exit(23)
with (native_output_lease(Path(root)) if os.name == 'nt' else nullcontext()):
    book = AccountAllocation(root, BookIdentity(scope, book_id, baseline), owner_check=lambda: None, wal=True)
    book.project_broker_batch(project, deadline=d)
    if phase == 'after_checkpoint':
        with closing(sqlite3.connect(book.path, timeout=0)) as checkpoint:
            busy, frames, copied = checkpoint.execute('PRAGMA wal_checkpoint(PASSIVE)').fetchone()
            assert busy == 0 and frames == copied and frames > 0
    os._exit(23)
"""
    values = (tmp_path, identity.account_scope_sha256, identity.financial_book_id, identity.baseline_sha256,
              actual.fill_id, actual.command_id, actual.quantity, actual.price_cny, actual.amount_cny,
              actual.fee_cny, actual.trading_day, actual.settlement_day, actual.source_sha256, actual.symbol,
              actual.side, event_id, phase)
    env = dict(os.environ)
    path = Path(allocation_module.__file__).resolve().parents[1]
    env['PYTHONPATH'] = os.pathsep.join(filter(None, (str(path), env.get('PYTHONPATH'))))
    result = subprocess.run([sys.executable, '-B', '-c', script, *map(str, values)], env=env, timeout=30)
    assert result.returncode == 23
    with (native_output_lease(tmp_path) if os.name == 'nt' else nullcontext()):
        _assert_broker_crash_replay(tmp_path, identity, event_id, raw, before, command, actual,
                                    committed=phase != 'before_commit')


def _assert_broker_crash_replay(tmp_path, identity, event_id, raw, before, command, actual, *, committed):
    successor = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    pending = successor.pending_events(replayable_only=True, deadline=deadline())
    assert [(event.event_id, event.raw_json) for event in pending] == ([] if committed else [(event_id, raw)])
    if not committed:
        assert view(successor, 'old') == before

    def replay():
        assert successor.apply_fill(actual, deadline=deadline()) is (not committed)
        successor.mark_event_applied(event_id, deadline=deadline())

    successor.project_broker_batch(replay, deadline=deadline())
    assert successor.apply_fill(actual, deadline=deadline()) is False
    assert successor.pending_events(replayable_only=True, deadline=deadline()) == ()
    assert pos(successor, 'old').quantity == 10020
    after = view(successor, 'old')
    assert after.ledger_cash_cny == before.ledger_cash_cny - D('40')
    assert after.reserved_cash_cny == before.reserved_cash_cny - D('40')
    assert after.pending_groups == before.pending_groups
    assert successor.lookup_prepared(command.wt_order_id, deadline=deadline()) == command


def test_strategy_observation_seeks_fill_index_after_migration(tmp_path):
    store, identity = book(tmp_path)
    _, _, command = prepare(store, 11000, 3000, 4000)
    first = fill(command, 20, fee=None)
    assert store.apply_fill(first, deadline=deadline())
    with closing(sqlite3.connect(store.path)) as db, db:
        db.execute('DROP TRIGGER asa_fill_strategy_insert')
        db.execute('DROP TRIGGER asa_fill_strategy_fee')
        db.execute('DROP TABLE asa_fill_strategy')
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None, require_existing=True, wal=True)
    try:
        assert reopened.view('old', deadline=deadline()).positions[0].quantity == 10020
        migrated = reopened.strategy_observation('old', deadline=deadline())
        assert [row.fill_id for row in migrated.fills] == [first.fill_id]
        assert migrated.strategy.unknown_fee_count == 1
        assert reopened.strategy_observation('new', deadline=deadline()).fills == ()
        second = fill(command, 10, fee='0')
        assert reopened.apply_fill(second, deadline=deadline())
        reopened.apply_fee(FeeFact(uid(), first.fill_id, D('1'), SHA), deadline=deadline())
        current = reopened.strategy_observation('old', deadline=deadline())
        assert current.strategy.unknown_fee_count == 0
        observed = current.fills
        assert {row.fill_id for row in observed} == {first.fill_id, second.fill_id}
        assert next(row for row in observed if row.fill_id == first.fill_id).fee_cny == D('1')
        with closing(sqlite3.connect(store.path)) as db:
            plan = db.execute('EXPLAIN QUERY PLAN SELECT fill_id FROM asa_fill_strategy '
                              'WHERE strategy_id=? ORDER BY fill_id DESC LIMIT 2001', ('old',)).fetchall()
            assert any('USING PRIMARY KEY (strategy_id=?)' in row[3] for row in plan)
            assert db.execute('SELECT count(*) FROM asa_fill_strategy').fetchone()[0] == 2
    finally:
        assert reopened.close(deadline())


def test_replay_lookup_seeks_the_original_order_index(tmp_path, monkeypatch):
    from contextlib import contextmanager

    store, _ = book(tmp_path)
    _, _, command = prepare(store, 11000, 3000, 4000)
    unseen_tag = uid()
    store.receive_broker_event('older-unbound', '8', json.dumps({'user_tag': unseen_tag}).encode(),
                               SHA, unseen_tag, deadline=deadline())
    tag = command.wt_order_id
    store.receive_broker_event('bound', '8', json.dumps({'user_tag': tag}).encode(),
                               SHA, tag, deadline=deadline())
    store.receive_event('later-local', '7', b'{}', SHA, deadline=deadline())
    original_transaction = store._transaction
    plans = []

    @contextmanager
    def observed_transaction(until):
        with original_transaction(until) as connection:
            class Reader:
                def execute(self, statement, parameters):
                    plans.extend(row[3] for row in connection.execute('EXPLAIN QUERY PLAN ' + statement, parameters))
                    return connection.execute(statement, parameters)

            yield Reader()

    monkeypatch.setattr(store, '_transaction', observed_transaction)
    first, second = store.pending_events(replayable_only=True, deadline=deadline())
    assert (first.event_id, second.event_id) == ('bound', 'later-local')
    assert store.pending_events(replayable_only=True, after_sequence=first.sequence, deadline=deadline()) == (second,)
    assert any('SEARCH inbox USING INDEX asa_inbox_pending_order (<expr>=? AND sequence>?)' in line
               for line in plans)


def current_fee(store, actual, value, *, receipt=None):
    """合成原柜台收件，费用观察顺序由持久收件取得。"""
    event_id = receipt or uid()
    raw = json.dumps(dict(trade_id=actual.fill_id, fee_cny=value, source_sha256=SHA),
                     sort_keys=True, separators=(',', ':')).encode()
    import hashlib
    store.receive_event(event_id, '8', raw, SHA, deadline=deadline())
    return FeeFact(event_id, actual.fill_id, D(value), SHA, source_event_id=event_id)


def test_current_fee_subcent_correction_preserves_principal(tmp_path):
    store, identity = book(tmp_path)
    _, _, command = prepare(store, 11000, 3000, 4000, fee='20')
    actual = fill(command, 1500, fee=None)
    store.apply_fill(actual, deadline=deadline())
    first = current_fee(store, actual, '5.01403')
    store.apply_fee(first, deadline=deadline())
    assert pos(store, 'old').quantity == 11000 and pos(store, 'new').quantity == 500
    assert view(store, 'old').cash_cny == D('7996.65731')
    assert view(store, 'new').cash_cny == D('998998.32866')
    assert view(store, 'old').provisional_fee_count == 1
    second = current_fee(store, actual, '5.02')
    store.apply_fee(second, deadline=deadline())
    assert view(store, 'old').cash_cny == D('7996.65')
    assert view(store, 'new').cash_cny == D('998998.33')
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    before = view(reopened, 'old'), view(reopened, 'new')
    reopened.apply_fee(second, deadline=deadline())
    reopened.apply_fee(first, deadline=deadline())
    assert (view(reopened, 'old'), view(reopened, 'new')) == before
    assert sum(v.cash_cny for v in before) == D('1006994.98')


def test_broker_fee_above_reservation_books_once_and_rechecks_buy_cash(tmp_path):
    store, identity = book(tmp_path, new_cash='1833')
    _, group, command = prepare(store, 10000, 300, 300, price='6.094', fee='3')
    actual = fill(command, 300, price='6.087', fee=None)
    store.apply_fill(actual, deadline=deadline())
    first = current_fee(store, actual, '5.18261')

    def audit_rows():
        with closing(sqlite3.connect(tmp_path/'account-allocation.sqlite3')) as db:
            return db.execute("SELECT identity,payload FROM asa_events WHERE identity LIKE 'fee_reservation_exceeded:%'").fetchall()

    def interrupted():
        store.apply_fee(first, deadline=deadline())
        raise RuntimeError('before commit')

    with pytest.raises(RuntimeError, match='before commit'):
        store.project_broker_batch(interrupted, deadline=deadline())
    assert audit_rows() == []
    assert store.apply_fee(first, deadline=deadline())
    close(store, group, command, 'filled')
    assert pos(store, 'new').quantity == 300
    assert view(store, 'new').cash_cny == D('1.71739')
    assert view(store, 'new').reserved_cash_cny == D('0')

    assert store.close(deadline())
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    assert not reopened.apply_fee(first, deadline=deadline())
    assert not reopened.apply_fill(actual, deadline=deadline())
    correction = current_fee(reopened, actual, '5.20')
    assert reopened.apply_fee(correction, deadline=deadline())
    assert view(reopened, 'new').cash_cny == D('1.70')
    assert pos(reopened, 'new').quantity == 300
    assert view(reopened, 'old').cash_cny == D('10000')
    event, audit = audit_rows()[0]
    assert audit_rows() == [(event, audit)]
    assert event == 'fee_reservation_exceeded:fee:' + first.event_id
    assert json.loads(audit) == dict(group_id=group, reserved_cents=300, paid_cents='518.261')

    target(reopened, 'new', 400, revision=2)
    plan = uid()
    reopened.plan(plan, (), deadline=deadline())
    allowed = reopened.preview_group(plan, CODE, 'buy', 100, D('6.094'), D('3'), deadline=deadline())
    assert allowed.quantity == 0


@pytest.mark.parametrize('observed_fee', ['3', '5.18261'])
def test_exhausted_fee_budget_preserves_original_reserve_for_unknown_fill(tmp_path, observed_fee):
    store, _ = book(tmp_path, new_cash='408.50')
    _, group, command = prepare(store, 10000, 100, 100, fee='3')
    first = fill(command, 50, fee=None)
    second = fill(command, 50, fee=None)
    store.apply_fill(first, deadline=deadline())
    store.apply_fill(second, deadline=deadline())
    close(store, group, command, 'filled')

    store.apply_fee(current_fee(store, first, observed_fee), deadline=deadline())
    current = view(store, 'new')
    assert current.unknown_fee_count == 1
    assert current.reserved_cash_cny == D('3')
    target(store, 'new', 200, revision=2)
    plan = uid()
    store.plan(plan, (), deadline=deadline())
    assert store.preview_group(plan, CODE, 'buy', 100, D('2'), D('3'), deadline=deadline()).quantity == 0

    store.apply_fee(current_fee(store, second, '0'), deadline=deadline())
    assert view(store, 'new').reserved_cash_cny == 0
    assert store.preview_group(plan, CODE, 'buy', 100, D('2'), D('3'), deadline=deadline()).quantity == 100


def test_final_fee_cannot_be_overwritten_by_current_observation(tmp_path):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100, fee='20')
    actual = fill(command, 100, fee=None)
    store.apply_fill(actual, deadline=deadline())
    store.apply_fee(current_fee(store, actual, '5.01403'), deadline=deadline())
    final = FeeFact(uid(), actual.fill_id, D('5.02'), SHA)
    store.apply_fee(final, deadline=deadline())
    assert view(store, 'new').cash_cny == D('999794.98')
    assert view(store, 'new').provisional_fee_count == 0
    store.apply_fee(current_fee(store, actual, '5.01'), deadline=deadline())
    assert view(store, 'new').cash_cny == D('999794.98')


def test_current_fee_requires_original_receipt_and_is_atomic(tmp_path):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100, fee='20')
    actual = fill(command, 100, fee=None)
    store.apply_fill(actual, deadline=deadline())
    before = view(store, 'new')
    with pytest.raises(AllocationError, match='fee_source_unproven'):
        store.apply_fee(FeeFact(uid(), actual.fill_id, D('5.01403'), SHA,
                               source_event_id=uid()), deadline=deadline())
    assert view(store, 'new') == before


def broker_fee(store, command, actual, amount, *, source_kind='query-result'):
    """沿实际券商批量收件入口，保留新观察与证明种类的区别。"""
    body = dict(trade_id=actual.fill_id, trading_date=20261106, fee_cny=amount,
                source_sha256=SHA, source_kind=source_kind, user_tag=command.wt_order_id,
                request_id=uid())
    raw = json.dumps(body, sort_keys=True, separators=(',', ':')).encode()
    inbox, prepared = store.receive_broker_event(uid(), '8', raw, SHA,
                                                command.wt_order_id, deadline=deadline())
    assert prepared.command_id == command.command_id
    return inbox, FeeFact(inbox.event_id, actual.fill_id, D(amount), SHA,
                          source_event_id=inbox.event_id)


def test_current_fee_round_trip_and_two_sources_do_not_grow_duplicates(tmp_path):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100, fee='20')
    actual = fill(command, 100, fee=None)
    store.apply_fill(actual, deadline=deadline())
    received = [broker_fee(store, command, actual, fee) for fee in ('5', '6', '5')]
    assert [r.sequence for r, _ in received] == sorted({r.sequence for r, _ in received})
    assert len({r.sequence for r, _ in received}) == 3
    # 同批先收件再投影，原 5 元证明重放保持其旧顺序。
    for _, fact in received:
        store.apply_fee(fact, deadline=deadline())
    store.apply_fee(received[0][1], deadline=deadline())
    assert view(store, 'new').cash_cny == D('999795')
    for i in range(12):
        _, fact = broker_fee(store, command, actual, '5',
                            source_kind='query-result' if i % 2 else 'derived-facts')
        store.apply_fee(fact, deadline=deadline())
    with sqlite3.connect(store.path) as db:
        assert db.execute('SELECT count(*) FROM asa_inbox').fetchone()[0] == 4


def test_current_fee_corrupt_source_is_rejected(tmp_path):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100, fee='20')
    actual = fill(command, 100, fee=None)
    store.apply_fill(actual, deadline=deadline())
    first = current_fee(store, actual, '5')
    before = view(store, 'new')
    with sqlite3.connect(store.path) as db:
        raw = db.execute('SELECT raw_json FROM asa_inbox WHERE event_id=?', (first.source_event_id,)).fetchone()[0]
        body = json.loads(raw); body['fee_cny'] = '6'
        db.execute('UPDATE asa_inbox SET raw_json=? WHERE event_id=?',
                   (json.dumps(body).encode(), first.source_event_id))
    with pytest.raises(AllocationError, match='storage_invalid'):
        store.apply_fee(replace(first, fee_cny=D('6')), deadline=deadline())
    assert view(store, 'new') == before


def test_current_fee_compaction_preserves_observation_and_continuation(tmp_path):
    from guanheng_wt_runtime.allocation_compaction import compact
    root = tmp_path / 'book'; root.mkdir()
    store, identity = book(root)
    _, _, command = prepare(store, 10000, 100, 100, fee='20')
    actual = fill(command, 100, fee=None)
    store.apply_fill(actual, deadline=deadline())
    for fee in ('5', '6', '5'):
        _, fact = broker_fee(store, command, actual, fee)
        store.apply_fee(fact, deadline=deadline())
    store.close(deadline())
    output = tmp_path / 'compacted'
    result = compact(root / 'account-allocation.sqlite3', output)
    assert result['candidate_receipts'] == 3
    reopened = AccountAllocation(output, identity, owner_check=lambda: None, require_existing=True)
    assert view(reopened, 'new').cash_cny == D('999795')
    _, fact = broker_fee(reopened, command, actual, '4.001')
    reopened.apply_fee(fact, deadline=deadline())
    assert view(reopened, 'new').cash_cny == D('999795.999')


def test_v3_final_fee_event_replay_after_upgrade_keeps_identity(tmp_path):
    store, identity = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100, fee='20')
    actual = fill(command, 100, fee=None)
    store.apply_fill(actual, deadline=deadline())
    final = FeeFact(uid(), actual.fill_id, D('5'), SHA)
    store.apply_fee(final, deadline=deadline())
    before = view(store, 'new')
    store.close(deadline())
    with sqlite3.connect(store.path) as db:
        assert 'source_event_id' not in db.execute('SELECT payload FROM asa_events WHERE identity=?',
                                                   ('fee:'+final.event_id,)).fetchone()[0]
        db.execute("UPDATE asa_identity SET value=replace(value, 'asa-book.v4', 'asa-book.v3')")
        records = db.execute('SELECT * FROM asa_record ORDER BY kind,id').fetchall()
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None, require_existing=True)
    reopened.apply_fee(final, deadline=deadline())
    assert view(reopened, 'new') == before
    with sqlite3.connect(reopened.path) as db:
        assert db.execute('SELECT * FROM asa_record ORDER BY kind,id').fetchall() == records


def test_current_fee_correction_rollback_and_concurrent_replay(tmp_path):
    store, identity = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100, fee='20')
    actual = fill(command, 100, fee=None)
    store.apply_fill(actual, deadline=deadline())
    initial = current_fee(store, actual, '5.01403')
    store.apply_fee(initial, deadline=deadline())
    correction = current_fee(store, actual, '4.001')
    before = view(store, 'new')

    def interrupted():
        store.apply_fee(correction, deadline=deadline())
        raise RuntimeError('synthetic interruption before commit')

    with pytest.raises(RuntimeError, match='synthetic interruption'):
        store.project_broker_batch(interrupted, deadline=deadline())
    assert view(store, 'new') == before
    reopened = AccountAllocation(tmp_path, identity, owner_check=lambda: None)
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(lambda _: reopened.apply_fee(correction, deadline=deadline()), range(12))) == 1
    assert view(reopened, 'new').cash_cny == D('999795.999')
    assert view(reopened, 'new').provisional_fee_count == 1


def test_fee_receipts_keep_invalid_and_valid_rows_in_same_batch(tmp_path):
    store, _ = book(tmp_path)
    _, _, command = prepare(store, 10000, 100, 100, fee='20')
    actual = fill(command, 100, fee=None)
    store.apply_fill(actual, deadline=deadline())
    first, fee = broker_fee(store, command, actual, '5')
    store.apply_fee(fee, deadline=deadline())
    facts = []
    for value in ('pending', '5'):
        body = dict(trade_id=actual.fill_id, trading_date=20261106, fee_cny=value,
                    source_sha256=SHA, source_kind='query-result', user_tag=command.wt_order_id,
                    request_id=uid())
        facts.append((uid(), json.dumps(body).encode(), SHA, command.wt_order_id))
    received = store.receive_broker_events('8', tuple(facts), deadline=deadline())
    assert len(received) == 2
    assert first.sequence < received[0][0].sequence < received[1][0].sequence
    assert json.loads(received[0][0].raw_json)['fee_cny'] == 'pending'
    assert json.loads(received[1][0].raw_json)['fee_cny'] == '5'
    # 坏费用保持为未投影原件，后继合法观察仍可走统一费用入口。
    last = received[1][0]
    store.apply_fee(FeeFact(last.event_id, actual.fill_id, D('5'), SHA,
                           source_event_id=last.event_id), deadline=deadline())
    assert view(store, 'new').cash_cny == D('999795')
    assert len(store.pending_events(deadline=deadline())) == 3
