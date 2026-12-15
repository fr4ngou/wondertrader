"""本地账本、策略分配、重放和异常事务，不使用实际账户。"""

from contextlib import closing
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "src/QmtAdapters"), str(ROOT / "strategies")]
from account_ledger import AccountLedger, Lot, cumulative_fee  # noqa: E402
from account_allocation import Allocation, split  # noqa: E402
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


def test_exclusive_owner_and_empty_database(tmp_path):
    from contextlib import ExitStack
    from types import SimpleNamespace
    import sqlite3
    from online_runtime import Launch
    from runtime_paths import allocation_file, has_allocation

    current = SimpleNamespace(
        enabled=True, expected=ID, root=tmp_path / "runs", allocation=None
    )
    with ExitStack() as stack:
        Launch.claim_account(current, stack)
        with pytest.raises(sqlite3.OperationalError), ExitStack() as other:
            Launch.claim_account(current, other)
    with closing(Allocation(allocation_file(tmp_path, ID), ID, fees)) as group:
        assert not has_allocation(tmp_path, ID)
        group.start({"A": "1000"}, snapshot)
    assert has_allocation(tmp_path, ID)
    with pytest.raises(ValueError, match="已有分账"), ExitStack() as stack:
        Launch.claim_account(current, stack)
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
