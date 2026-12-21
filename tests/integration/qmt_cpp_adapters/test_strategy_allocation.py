"""本地账本、策略分配、重放和异常事务，不使用实际账户。"""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src/QmtAdapters"), str(ROOT / "strategies")]
from account_ledger import AccountLedger, Lot, cumulative_fee  # noqa: E402
from account_allocation import Allocation, encode, split  # noqa: E402
from proxy.paper_config import DEFAULTS  # noqa: E402


DAY = 20261215
ETF = "510300.SH"
ID = {
    "source_id": "mock",
    "binding_id": "one",
    "active_trade_route": "local_paper",
    "paper_ledger_generation": "first",
}


def fees(gross, symbol, side):
    return cumulative_fee(gross, DEFAULTS)


def snapshot(cash=10000000, positions=None):
    return dict(
        identity=ID,
        available=cash,
        day=DAY,
        positions=positions or {},
        sellable={},
        working=False,
        frozen=0,
    )


def test_fifo_precision_and_profit():
    book = AccountLedger.open("200000")
    book.apply_fill(ETF, DAY, 1, 100, 10001, 5000)
    book.apply_fill(ETF, DAY, 1, 100, 12001, 5000)
    with pytest.raises(ValueError):
        book.apply_fill(ETF, DAY, 2, 150, 13000, 5000)
    assert book.position(ETF, DAY)["sellable_quantity"] == 0
    book.apply_fill(ETF, DAY + 1, 2, 150, 13000, 5000)
    assert book.positions[ETF] == [Lot(DAY, 50, 602550)]
    assert book.valuation({ETF: 13000}) == dict(
        market_value=650000,
        equity=200384800,
        pnl=384800,
        realized=337350,
        unrealized=47450,
    )
    assert split(5, [1, 1, 1]) == [2, 2, 1]
    assert book.available(300) == book.cash - 300


@pytest.mark.parametrize("difference", [-1, 1])
def test_paper_requires_exact_cash_even_with_unallocated_funds(tmp_path, difference):
    with closing(Allocation(tmp_path / "paper", ID, fees)) as group:
        group.start({"A": "4000"}, snapshot)
        changed = snapshot(10000000 + difference)
        assert group.reconcile(changed, allow_reduce_only=True) == "cash_mismatch"
        with pytest.raises(ValueError, match="资金或持仓不符"):
            group.reconcile(changed)


def test_start_and_restart(tmp_path):
    file = tmp_path / "db"
    with closing(Allocation(file, ID, fees)) as group:
        seeds = {"A": "4000", "B": "5000"}
        assert group.preview(seeds, 10000000)["required"] == 9000000
        with pytest.raises(ValueError, match="差额"):
            group.start(seeds, lambda: snapshot(8999999))
        assert not group.books()
        group.start(seeds, snapshot)
        assert group.account()["unallocated"] == 1000000
        with pytest.raises(ValueError, match="差额"):
            group.start({"C": "2000"}, snapshot)
        with pytest.raises(ValueError, match="初始资金"):
            group.start({"A": "1000"}, snapshot)
        with pytest.raises(ValueError, match="身份"):
            group.start(seeds, lambda: dict(snapshot(), identity={"binding_id": "two"}))
    with closing(Allocation(file, ID, fees)) as group:
        assert group.start(seeds, snapshot)["required"] == 0
    with pytest.raises(ValueError, match="身份"):
        Allocation(file, dict(ID, paper_ledger_generation="reset"), fees)


@pytest.mark.parametrize(
    "qty,owned", [(100, [100, 0]), (400, [300, 100]), (500, [300, 200])]
)
def test_partial_terminal_first_and_restart(tmp_path, qty, owned):
    file = tmp_path / "db"
    seeds = {"A": "4000", "B": "5000"}
    with closing(Allocation(file, ID, fees)) as group:
        group.start(seeds, snapshot)
        args = ("intent", ETF, DAY, 10000, {"B": 200, "A": 300}, snapshot)
        order = group.prepare(*args)
        assert order["quantity"] == 500
        assert group.prepare(*args) is None
        command = order["command_id"]
        group.apply(command, DAY, ETF, 1, terminal=qty)
        assert group.pending()
        with pytest.raises(ValueError):
            group.apply(
                command, DAY, ETF, 1, execution="bad", quantity=qty + 1, price=10000
            )
        assert not group.books()["A"].positions
        for _ in range(2):
            group.apply(
                command,
                DAY,
                ETF,
                1,
                execution="deal",
                quantity=qty,
                price=9999, executed_ms=1797300000000,
                cursor=b"1",
            )
        assert not group.pending()
        assert group.account()["cursor"] == b"1"
        with pytest.raises(ValueError, match="冲突"):
            group.apply(
                command, DAY, ETF, 1, execution="deal", quantity=qty, price=9998
            )
    with closing(Allocation(file, ID, fees)) as group:

        def observe():
            return snapshot(10000000 - qty * 9999 - 5000, {ETF: qty})

        assert group.start(seeds, observe)["required"] == 0
        assert [
            b.position(ETF, DAY)["quantity"] for b in group.books().values()
        ] == owned
        assert (
            group.view("A", DAY, {ETF: 9999})["positions"][ETF]["sellable_quantity"]
            == 0
        )
        assert group.reserves() == ({}, {})
        if qty < 500:
            order = group.prepare(
                "next", ETF, DAY, 10000, {"A": 300, "B": 200}, observe
            )
            assert order["quantity"] == 500 - qty


def test_profits_available_and_no_cross_spending(tmp_path):
    with closing(Allocation(tmp_path / "db", ID, fees, [ETF])) as group:
        group.start({"A": "2000", "B": "8000"}, snapshot)
        with pytest.raises(ValueError, match="成员资金"):
            group.prepare("x", ETF, DAY, 10000, {"A": 200}, snapshot)
        buy = group.prepare("buy", ETF, DAY, 10000, {"A": 100}, snapshot)["command_id"]
        assert group.view("A", DAY, {})["available"] == 995000
        with pytest.raises(ValueError):
            group.apply(buy, DAY, ETF, 1, execution="1", quantity=100, price=10000)
        assert not group.db.execute("SELECT * FROM fills").fetchall()
        group.apply(buy, DAY, ETF, 1, execution="1", quantity=100, price=10000, executed_ms=1797300000000)
        group.apply(buy, DAY, ETF, 1, terminal=100)

        def holding():
            return dict(snapshot(8995000, {ETF: 100}), sellable={ETF: 100})

        with pytest.raises(ValueError, match="冲突"):
            group.prepare("both", ETF, DAY, 12000, {"A": 0, "B": 100}, holding)
        sale = group.prepare("sell", ETF, DAY, 12000, {"A": 0}, holding)["command_id"]
        assert (
            group.view("A", DAY, {ETF: 12000})["positions"][ETF]["sellable_quantity"]
            == 0
        )
        group.apply(sale, DAY, ETF, 2, execution="2", quantity=100, price=12000)
        group.apply(sale, DAY, ETF, 2, terminal=100)
        assert group.view("A", DAY, {})["available"] == 2190000
        assert group.view("B", DAY, {})["available"] == 8000000
        assert group.prepare(
            "reinvest", ETF, DAY, 10000, {"A": 200}, lambda: snapshot(10190000)
        )


def test_exclusive_owner_and_empty_database(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from types import SimpleNamespace
    from host.account_locks import AccountBusyError, AccountWriteLock
    from online_runtime import Launch
    from runtime_paths import allocation_file, has_allocation

    monkeypatch.setenv("GUANHENG_ACCOUNT_LOCK_ROOT", str(tmp_path / "locks"))
    current = SimpleNamespace(
        enabled=True, expected=ID, root=tmp_path / "runs", allocation=None
    )
    # 旧入口禁止可写启动，只读观察允许通过
    with pytest.raises(ValueError, match="strategies.host run"), ExitStack() as stack:
        Launch.claim_account(current, stack)
    with ExitStack() as stack:
        Launch.claim_account(SimpleNamespace(enabled=False, expected=ID, root=tmp_path / "runs", allocation=None), stack)

    # V2 用户级账户排他锁互斥与空库/分账拦截
    with ExitStack() as stack:
        lock = stack.enter_context(AccountWriteLock(ID, run_id="1" * 32, strategy_id="s1"))
        with pytest.raises(AccountBusyError), ExitStack() as other:
            other.enter_context(AccountWriteLock(ID, run_id="2" * 32, strategy_id="s2"))
        lock.verify_allocation_mode(allocation_enabled=False, state_root=tmp_path)
    alloc_path = allocation_file(tmp_path, ID)
    alloc_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(Allocation(alloc_path, ID, fees)) as group:
        assert not has_allocation(tmp_path, ID)
        group.start({"A": "1000"}, snapshot)
    assert has_allocation(tmp_path, ID)
    with pytest.raises(ValueError, match="已有分账"), ExitStack() as stack:
        lock = stack.enter_context(AccountWriteLock(ID, run_id="3" * 32, strategy_id="s1"))
        lock.verify_allocation_mode(allocation_enabled=False, state_root=tmp_path)
    assert not has_allocation(tmp_path, dict(ID, paper_ledger_generation="other"))


def test_inventory_split_remainder_and_recovery(tmp_path):
    file = tmp_path / "db"
    seeds = {"A": "2000", "B": "3000"}
    other = "000001.SZ"
    obs = dict(
        snapshot(positions={ETF: 500, other: 700}), sellable={ETF: 300, other: 700}
    )
    scope = dict(instruments=["SSE.ETF.510300", "SZSE.ETF.159780"])
    with closing(Allocation(file, ID, fees)) as group:
        initial = group.inventory(obs, seeds, scope)
        baseline = initial["baseline"]
        assert (
            next(r for r in initial["holdings"] if r["symbol"] == "159780.SZ")[
                "quantity"
            ]
            == 0
        )
        for bad in (
            {"A": {ETF: 501}},
            {"A": {ETF: -1}},
            {"A": {other: 1}},
            {"C": {ETF: 1}},
            {"A": {"159780.SZ": 1}},
            {"A": {ETF: True}},
        ):
            with pytest.raises(ValueError):
                group.inventory(
                    obs, seeds, dict(scope, baseline=baseline, quantities=bad)
                )
        choice = dict(
            scope, baseline=baseline, quantities={"B": {ETF: 200}, "A": {ETF: 200}}
        )
        with pytest.raises(ValueError, match="基线"):
            group.start(
                seeds,
                lambda: dict(obs, available=10000001),
                inventory=choice,
                baseline=baseline,
            )
        with pytest.raises(ValueError):
            group.start(
                seeds, lambda: obs, inventory=choice, baseline=baseline, stamp=123
            )
        assert not group.account() and not group.books()
        group.start(
            seeds,
            lambda: obs,
            inventory=choice,
            baseline=baseline,
            marks={ETF: 10000},
            stamp=123,
            cursor=b"old",
        )
        assert group.account()["cursor"] == b"old"
        assert group.view("A", DAY, {ETF: 10000})["pnl"] == 0
        assert group.view("B", DAY, {ETF: 11000})["pnl"] == 200000
        assert [
            b.position(ETF, DAY)["sellable_quantity"] for b in group.books().values()
        ] == [200, 100]
        assert not group.db.execute("SELECT * FROM fills").fetchall()
        with pytest.raises(ValueError, match="成员可卖"):
            group.prepare("sell", ETF, DAY, 10000, {"B": 0}, lambda: obs)
    with closing(Allocation(file, ID, fees)) as group:
        with pytest.raises(ValueError, match="重新接管"):
            group.start(seeds, lambda: obs, inventory=choice, baseline=baseline)
        with pytest.raises(ValueError, match="持仓"):
            group.start(seeds, snapshot, inventory=scope)
        with pytest.raises(ValueError, match="范围"):
            group.start(
                seeds, lambda: obs, inventory=dict(instruments=["SZSE.ETF.159780"])
            )
        tomorrow = dict(obs, day=DAY + 1, sellable=obs["positions"])
        assert group.start(seeds, lambda: tomorrow, inventory=scope)["required"] == 0
        assert (
            group.view("B", DAY + 1, {ETF: 10000})["positions"][ETF][
                "sellable_quantity"
            ]
            == 200
        )
        assert other not in group.books()["A"].positions


def test_route_epoch_switch_preserves_ledger_and_strategy_recovery(tmp_path):
    from runtime_paths import allocation_file, has_allocation, ledger_digest, recovery_id

    cert = tmp_path / "cert.pem"
    cert.write_text("mock-cert")
    proxy = dict(ca_file=str(cert), client_id_file=str(cert))
    epoch1 = dict(ID, route_epoch=1)
    epoch3 = dict(ID, route_epoch=3)

    assert allocation_file(tmp_path, epoch1) == allocation_file(tmp_path, epoch3)
    assert recovery_id(ledger_digest(epoch1), proxy) == recovery_id(ledger_digest(epoch3), proxy)

    file = allocation_file(tmp_path, epoch1)
    file.parent.mkdir(parents=True, exist_ok=True)
    seeds = {"A": "5000"}
    with closing(Allocation(file, epoch1, fees, [ETF])) as group:
        group.start(seeds, lambda: dict(snapshot(), identity=epoch1), cursor=b"c1", route_epoch=1)
        buy = group.prepare("b1", ETF, DAY, 10000, {"A": 200}, lambda: dict(snapshot(), identity=epoch1))
        group.apply(buy["command_id"], DAY, ETF, 1, execution="e1", quantity=200, price=10000,
                    executed_ms=1797300000000, cursor=b"c2")
        group.apply(buy["command_id"], DAY, ETF, 1, terminal=200, cursor=b"c3")
    assert has_allocation(tmp_path, epoch3)

    def epoch3_obs():
        return dict(snapshot(10000000 - 200 * 10000 - 5000, {ETF: 200}),
                    identity=epoch3, sellable={ETF: 200})

    with closing(Allocation(file, epoch3, fees, [ETF])) as group:
        check = group.start(seeds, epoch3_obs, cursor=b"c-new", reset_cursor=True, route_epoch=3)
        assert check["required"] == 0 and check["new"] == []
        assert group.account()["cursor"] == b"c-new" and group.account()["route_epoch"] == 3
        view = group.view("A", DAY, {ETF: 11000})
        assert view["initial"] == 5000000
        assert view["positions"][ETF]["quantity"] == 200
        assert view["pnl"] == 195000
    for invalid in (
        dict(epoch3, paper_ledger_generation="reset"),
        dict(epoch3, binding_id="other"),
        dict(epoch3, active_trade_route="qmt_counter"),
        dict(epoch3, source_id="other"),
    ):
        with pytest.raises(ValueError, match="身份"):
            Allocation(file, invalid, fees, [ETF])


def test_odd_lot_conversion_merging_and_fee_budget(tmp_path):
    from account_allocation import affordable_buy

    # 10 万元本金、10 元单价、万三佣金（最低 5 元）、按笔额外预留 5 元：可买 99 手而非按每手扣 500 元。
    assert affordable_buy(100000000, 10000, 10000, ETF, fees, lot=100, extra_reserve=5000) == 9900
    assert affordable_buy(1005000, 10000, 100, ETF, fees, lot=100, extra_reserve=0) == 100
    assert affordable_buy(1004999, 10000, 100, ETF, fees, lot=100, extra_reserve=0) == 0

    seeds = {"A": "5000", "B": "5000"}
    scope = dict(instruments=["SSE.ETF.510300"])
    initial_obs = dict(snapshot(10000000, {ETF: 250}), sellable={ETF: 250})
    with closing(Allocation(tmp_path / "odd.db", ID, fees, [ETF])) as group:
        base = group.inventory(initial_obs, seeds, scope)["baseline"]
        # A 接管 150 股，B 接管 100 股，整户合计可卖 250 股。
        choice = dict(scope, baseline=base, quantities={"A": {ETF: 150}, "B": {ETF: 100}})
        group.start(seeds, lambda: initial_obs, inventory=choice, baseline=base,
                    marks={ETF: 10000}, stamp=1797300000000)

        # 1) A 加仓至 300 股：差额 150 股向下取整为买入 100 股（目标 250 股）
        adjusted, skipped = group.executable_targets(ETF, DAY, 10000, {"A": 300}, initial_obs)
        assert adjusted == {"A": 250} and skipped == []

        # 2) A 减仓至 50 股：卖出 100 股整手
        adjusted, skipped = group.executable_targets(ETF, DAY, 10000, {"A": 50}, initial_obs)
        assert adjusted == {"A": 50} and skipped == []

        # 3) A 单独清仓至 0 股（整户可卖 250 股）：无法清零股，先执行合法整手 100 股（目标调整为 50 股）
        adjusted, skipped = group.executable_targets(ETF, DAY, 10000, {"A": 0}, initial_obs)
        assert adjusted == {"A": 50} and skipped == []
        sale = group.prepare("sell-100", ETF, DAY, 10000, adjusted, lambda: initial_obs, raw_targets={"A": 0})
        assert sale["quantity"] == 100
        group.apply(sale["command_id"], DAY, ETF, 2, execution="s1", quantity=100, price=10000)
        group.apply(sale["command_id"], DAY, ETF, 2, terminal=100)

        after_100 = dict(snapshot(10995000, {ETF: 150}), sellable={ETF: 150})
        # 4) A 仅剩 50 股零股继续单独清仓，而整户可卖 150 股：记录 odd_lot_blocked 跳过，不抛错
        adjusted, skipped = group.executable_targets(ETF, DAY, 10000, {"A": 0}, after_100)
        assert adjusted == {} and skipped == [("A", "odd_lot_blocked")]

        # 5) A(50 股) 与 B(100 股) 同时清仓：合并后等于整户可卖 150 股，一次性清空零股
        adjusted, skipped = group.executable_targets(ETF, DAY, 10000, {"A": 0, "B": 0}, after_100)
        assert adjusted == {"A": 0, "B": 0} and skipped == []
        clear_all = group.prepare("sell-150", ETF, DAY, 10000, adjusted, lambda: after_100)
        assert clear_all["quantity"] == 150


@pytest.mark.parametrize("has_epoch_column", [False, True])
@pytest.mark.parametrize("old_epoch", [1, None])
def test_legacy_pending_order_route_epoch(tmp_path, has_epoch_column, old_epoch):
    from paper_allocation import _check_recovery

    path = tmp_path / "old.sqlite"
    seeds = {"A": "5000"}
    obs = snapshot()
    with closing(Allocation(path, ID, fees)) as group:
        group.start(seeds, lambda: obs, cursor=b"old")
        order = group.prepare("buy", ETF, DAY, 10000, {"A": 100}, lambda: obs)
    with closing(sqlite3.connect(path)) as db, db:
        if old_epoch is not None:
            db.execute("UPDATE account SET identity=?", (encode(dict(ID, route_epoch=old_epoch)),))
        if not has_epoch_column:
            db.execute("ALTER TABLE account DROP COLUMN route_epoch")
    with closing(Allocation(path, dict(ID, route_epoch=3), fees)) as group:
        row = group.account()
        assert row["route_epoch"] == old_epoch and row["cursor"] == b"old"
        pending = group.pending()
        assert [p["command"] for p in pending] == [order["command_id"]]
        match = "跨路由切换" if old_epoch else "无法核实未结委托的路由代次"
        with pytest.raises(ValueError, match=match):
            _check_recovery(pending, seeds, [], {}, account=row, expected_epoch=3)
        if old_epoch:
            _check_recovery(pending, seeds, [], {}, account=row, expected_epoch=1)


@pytest.mark.parametrize("quantities, selected", [
    ({"A": 50, "B": 50, "C": 50}, {"A": 0, "B": 0}),
    ({"A": 150, "B": 80, "C": 20, "D": 20}, {"A": 50, "B": 0, "C": 0}),
])
def test_round_lot_from_subset_of_members(tmp_path, quantities, selected):
    seeds = dict.fromkeys(quantities, "2000")
    qty = sum(quantities.values()) + 50  # 账户另有未分配持仓，不得用于合单。
    obs = dict(snapshot(positions={ETF: qty}), sellable={ETF: qty})
    scope = dict(instruments=["SSE.ETF.510300"])
    with closing(Allocation(tmp_path / "subset.sqlite", ID, fees)) as group:
        baseline = group.inventory(obs, seeds, scope)["baseline"]
        choice = dict(scope, baseline=baseline, quantities={name: {ETF: n} for name, n in quantities.items()})
        group.start(seeds, lambda: obs, inventory=choice, baseline=baseline,
                    marks={ETF: 10000}, stamp=1797300000000)
        adjusted, _ = group.executable_targets(ETF, DAY, 10000, dict.fromkeys(seeds, 0), obs)
        assert adjusted == selected
        order = group.prepare("combined-sell", ETF, DAY, 10000, adjusted, lambda: obs)
        assert order["quantity"] == sum(quantities[name] - target for name, target in selected.items())
