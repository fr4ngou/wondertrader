"""Tests for read-only allocation ledger queries and daily replay parity."""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest

REPO_ROOT = Path(__file__).resolve().parents[3]
for _rel in ("strategies", "src/QmtAdapters"):
    _path = str((REPO_ROOT / _rel).resolve())
    if _path not in sys.path:
        sys.path.insert(0, _path)

from account_allocation import (  # noqa: E402
    Allocation,
    encode,
    ledger_has_members,
    ledger_member_ids,
    ledger_symbols,
    read_allocation_ledger,
)
from account_ledger import cumulative_fee  # noqa: E402

FEE_CFG = {"commission_bps": "2.5", "sell_tax_bps": "0", "minimum_fee": "5"}
IDENTITY = {
    "source_id": "src-test",
    "binding_id": "bind-test",
    "active_trade_route": "local_paper",
    "paper_ledger_generation": "gen-1",
}


def _fee(gross, _symbol, _side):
    return cumulative_fee(gross, FEE_CFG, taxable=False)


def _snapshot(day, available, positions, sellable, *, yesterday=None, working=0, frozen=0, order_rows=()):
    return {
        "identity": IDENTITY,
        "day": day,
        "available": available,
        "positions": dict(positions),
        "sellable": dict(sellable),
        "yesterday": dict(sellable if yesterday is None else yesterday),
        "working": working,
        "frozen": frozen,
        "order_rows": list(order_rows),
    }


class AllocationReadViewTests(unittest.TestCase):
    def test_opening_multi_day_shared_fill_and_pending_orders(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            alloc = Allocation(str(db_path), IDENTITY, _fee)
            try:
                snap0 = _snapshot(
                    20261221,
                    1_000_000_000,
                    {"510300.SH": 1000},
                    {"510300.SH": 600},
                    yesterday={"510300.SH": 600},
                )
                seeds = {"g1/a": 200000, "g1/b": 200000}
                inv = {
                    "instruments": ["SSE.ETF.510300", "SZSE.ETF.159780"],
                }
                preview = alloc.inventory(snap0, seeds, inv)
                inv["quantities"] = {"g1/a": {"510300.SH": 1000}}
                inv["baseline"] = preview["baseline"]
                alloc.start(
                    seeds,
                    lambda: snap0,
                    inventory=inv,
                    baseline=preview["baseline"],
                    stamp=1766280000000,
                    marks={"510300.SH": 4000},
                )

                # Day 1: merged buy 159780.SZ (a: 200, b: 100) @ 1.000
                cmd = alloc.prepare(
                    "dec-buy-1",
                    "159780.SZ",
                    20261221,
                    1000,
                    {"g1/a": 200, "g1/b": 100},
                    lambda: snap0,
                )
                alloc.apply(
                    cmd["command_id"],
                    20261221,
                    "159780.SZ",
                    1,
                    execution="fill-1",
                    quantity=300,
                    price=1000,
                    executed_ms=1766281000000,
                )
                alloc.apply(
                    cmd["command_id"],
                    20261221,
                    "159780.SZ",
                    1,
                    terminal=300,
                )

                # Day 2: a sells 200 shares of 510300.SH @ 4.100
                a_book = alloc.books()["g1/a"]
                b_book = alloc.books()["g1/b"]
                snap2 = _snapshot(
                    20261222,
                    a_book.cash + b_book.cash + 600_000_000,
                    {"510300.SH": 1000, "159780.SZ": 300},
                    {"510300.SH": 1000, "159780.SZ": 300},
                )
                cmd2 = alloc.prepare(
                    "dec-sell-2",
                    "510300.SH",
                    20261222,
                    4100,
                    {"g1/a": 800},
                    lambda: snap2,
                )
                alloc.apply(
                    cmd2["command_id"],
                    20261222,
                    "510300.SH",
                    2,
                    execution="fill-2",
                    quantity=200,
                    price=4100,
                    executed_ms=1766367000000,
                )
                alloc.apply(
                    cmd2["command_id"],
                    20261222,
                    "510300.SH",
                    2,
                    terminal=200,
                )

                # Day 2: open pending buy for a (100 @ 1.050) and pending sell for b (100 @ 1.100)
                a_book = alloc.books()["g1/a"]
                b_book = alloc.books()["g1/b"]
                snap3 = _snapshot(
                    20261222,
                    a_book.cash + b_book.cash + 600_000_000,
                    {"510300.SH": 800, "159780.SZ": 300},
                    {"510300.SH": 800, "159780.SZ": 300},
                )
                cmd_pb = alloc.prepare(
                    "dec-open-buy",
                    "159780.SZ",
                    20261222,
                    1050,
                    {"g1/a": 300},
                    lambda: snap3,
                    dispatch=("owner", 1800000000000),
                )
                alloc.accepted(
                    cmd_pb["command_id"],
                    20261222,
                    SimpleNamespace(
                        instrument=SimpleNamespace(stock_code="159780.SZ"),
                        side=1,
                        broker_order_id="BRK-1",
                        created_at_ms=1766368000000,
                        ordered_quantity=100,
                    ),
                    b"cur-1",
                )
                expected_a = alloc.view("g1/a", 20261222, {"510300.SH": 4200, "159780.SZ": 1020})
            finally:
                alloc.close()

            self.assertEqual(ledger_member_ids(db_path), ["g1/a", "g1/b"])
            self.assertTrue(ledger_has_members(db_path, ["g1/a"]))
            self.assertFalse(ledger_has_members(db_path, ["other/x"]))

            symbols, first_day = ledger_symbols(db_path, ["g1/a"])
            self.assertEqual(symbols, {"510300.SH", "159780.SZ"})
            self.assertEqual(first_day, 20261221)

            result = read_allocation_ledger(
                db_path,
                trading_day=20261222,
                marks={"510300.SH": 4200, "159780.SZ": 1020},
                daily_closes={
                    "510300.SH": {20261221: 4050, 20261222: 4200},
                    "159780.SZ": {20261221: 1010, 20261222: 1020},
                },
                trading_days=[20261221, 20261222],
                fee_fn=_fee,
                member_ids=["g1/a", "g1/b"],
            )
            self.assertTrue(result["available"])
            self.assertFalse(result["live"])
            by_id = {m["id"]: m for m in result["members"]}
            a = by_id["g1/a"]
            b = by_id["g1/b"]

            # Parity with Allocation.view()
            self.assertEqual(a["cash"], expected_a["cash"])
            self.assertEqual(a["frozen_cash"], expected_a["frozen"])
            self.assertEqual(a["available_cash"], expected_a["available"])
            self.assertEqual(a["market_value"], expected_a["market_value"])
            self.assertEqual(a["equity"], expected_a["equity"])
            self.assertEqual(a["pnl"], expected_a["pnl"])
            self.assertEqual(a["unrealized"], expected_a["unrealized"])
            self.assertEqual(a["realized"], expected_a["realized"])

            # Shared fill fee split (minimum fee 5000 mills split 200:100 -> 3333 / 1667)
            a_shared = [f for f in a["fills"] if f["event_id"] == "fill-1"][0]
            b_shared = [f for f in b["fills"] if f["event_id"] == "fill-1"][0]
            self.assertTrue(a_shared["shared"])
            self.assertEqual(a_shared["fee"] + b_shared["fee"], 5000)
            self.assertEqual(a_shared["fee"], 3333)
            self.assertEqual(b_shared["fee"], 1667)

            # Onroad buy reflected on position and orders
            a_159 = {p["symbol"]: p for p in a["positions"]}["159780.SZ"]
            self.assertEqual(a_159["onroad_buy_quantity"], 100)
            self.assertEqual(a["orders"][0]["state"], "pending")
            self.assertEqual(a["orders"][0]["broker_order_id"], "BRK-1")

            # Daily replay parity
            self.assertTrue(a["curve_replayed"])
            self.assertTrue(b["curve_replayed"])
            self.assertEqual([d["day"] for d in a["daily"]], [20261221, 20261222])
            self.assertEqual(a["daily"][-1]["equity"], a["equity"])
            self.assertEqual(a["daily"][-1]["pnl"], a["pnl"])
            self.assertEqual(a["daily"][-1]["cash"], a["cash"])
            self.assertEqual(a["daily"][0]["buy_count"], 1)
            self.assertEqual(a["daily"][1]["sell_count"], 1)

    def test_replay_mismatch_falls_back_to_snapshot_point(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "ledger.sqlite"
            alloc = Allocation(str(db_path), IDENTITY, _fee)
            try:
                snap = _snapshot(20261221, 500_000_000, {}, {})
                alloc.start({"g1/a": 100000}, lambda: snap)
                book = alloc.books()["g1/a"]
                book.cash -= 12345  # simulate out-of-band ledger drift
                alloc.db.execute(
                    "UPDATE members SET book=? WHERE id=?",
                    (encode(asdict(book)), "g1/a"),
                )
            finally:
                alloc.close()

            result = read_allocation_ledger(
                db_path,
                trading_day=20261222,
                trading_days=[20261221, 20261222],
                member_ids=["g1/a"],
            )
            a = result["members"][0]
            self.assertFalse(a["curve_replayed"])
            self.assertEqual(len(a["daily"]), 1)
            self.assertEqual(a["daily"][0]["day"], 20261222)
            self.assertEqual(a["daily"][0]["cash"], a["cash"])

            # Verify read-only didn't mutate the drifted row
            with closing(sqlite3.connect(db_path)) as check:
                raw = json.loads(check.execute("SELECT book FROM members WHERE id='g1/a'").fetchone()[0])
                self.assertEqual(raw["cash"], 100_000_000 - 12345)

    def test_view_retains_cached_snapshot_when_market_busy(self):
        gh_root = str((REPO_ROOT / "apps/guanheng").resolve())
        if gh_root not in sys.path:
            sys.path.insert(0, gh_root)
        from guanheng_app import strategy_allocation_view as sav
        from guanheng_app.strategy_allocation_view import (
            build_strategy_allocation_view,
            clear_allocation_view_cache,
        )

        clear_allocation_view_cache()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                runs_root = root / "runs"
                runs_root.mkdir()
                acct_dir = root / "allocation" / ("a" * 64)
                acct_dir.mkdir(parents=True)
                db_path = acct_dir / "ledger.sqlite"
                alloc = Allocation(str(db_path), IDENTITY, _fee)
                try:
                    snap0 = _snapshot(
                        20261221,
                        1_000_000_000,
                        {"510300.SH": 1000},
                        {"510300.SH": 1000},
                    )
                    seeds = {"g1/a": 200000}
                    inv = {"instruments": ["SSE.ETF.510300"]}
                    preview = alloc.inventory(snap0, seeds, inv)
                    inv["quantities"] = {"g1/a": {"510300.SH": 1000}}
                    inv["baseline"] = preview["baseline"]
                    alloc.start(
                        seeds,
                        lambda: snap0,
                        inventory=inv,
                        baseline=preview["baseline"],
                        stamp=1766280000000,
                        marks={"510300.SH": 4000},
                    )
                finally:
                    alloc.close()

                class FakeMarket:
                    def __init__(self, busy=False):
                        self.busy = busy
                        self.batch_calls = 0
                        self.snap_calls = 0

                    def snapshots(self, symbols, _deadline):
                        self.snap_calls += 1
                        if self.busy:
                            return {}
                        return {
                            "510300.SH": {
                                "last_price": 4.12,
                                "trading_day": 20261222,
                                "observed_at": "2026-12-22T07:00:00+00:00",
                                "previous_close": 4.05,
                            }
                        }

                    def daily_closes_batch(self, symbols, _first_date, _deadline):
                        self.batch_calls += 1
                        if self.busy:
                            return {}
                        return {"510300.SH": {20261221: 4.05, 20261222: 4.12}}

                settings = SimpleNamespace(runs_root=str(runs_root))
                ctrl = SimpleNamespace(runs_root=runs_root)
                mkt = FakeMarket(busy=False)
                first = build_strategy_allocation_view(
                    settings, ctrl, mkt, None, group_id="g1", strategy_id="a"
                )
                self.assertTrue(first["available"])
                self.assertEqual(mkt.snap_calls, 1)
                self.assertEqual(mkt.batch_calls, 1)
                p1 = first["members"][0]["positions"][0]
                self.assertEqual(p1["price_source"], "snapshot")
                self.assertEqual(p1["last_price_cny"], "4.12")
                self.assertIsNotNone(first["members"][0]["summary"]["equity_cny"])

                # Within 5s snapshot TTL: neither snapshots nor daily batch re-called
                fresh = build_strategy_allocation_view(
                    settings, ctrl, mkt, None, group_id="g1", strategy_id="a"
                )
                self.assertTrue(fresh["available"])
                self.assertEqual(mkt.snap_calls, 1)
                self.assertEqual(mkt.batch_calls, 1)
                self.assertEqual(fresh["members"][0]["positions"][0]["price_source"], "snapshot")

                # Expire snapshot cache entry and simulate transient QMT timeout
                with sav._CACHE_LOCK:
                    _, q = sav._SNAPSHOT_CACHE["510300.SH"]
                    sav._SNAPSHOT_CACHE["510300.SH"] = (0.0, q)
                mkt.busy = True
                second = build_strategy_allocation_view(
                    settings, ctrl, mkt, None, group_id="g1", strategy_id="a"
                )
                self.assertTrue(second["available"])
                self.assertEqual(mkt.snap_calls, 2)
                # Daily cache hit avoids re-querying within TTL
                self.assertEqual(mkt.batch_calls, 1)
                m2 = second["members"][0]
                p2 = m2["positions"][0]
                self.assertEqual(p2["price_source"], "cached_snapshot")
                self.assertEqual(p2["last_price_cny"], "4.12")
                self.assertIsNotNone(p2["market_value_cny"])
                self.assertIsNotNone(p2["float_profit_cny"])
                self.assertIsNotNone(m2["summary"]["equity_cny"])
                self.assertIsNotNone(m2["summary"]["pnl_cny"])
                self.assertIsNotNone(m2["summary"]["market_value_cny"])
                self.assertIsNotNone(m2["summary"]["unrealized_cny"])

                from unittest.mock import Mock
                clear_allocation_view_cache()
                mkt.daily_closes_batch = Mock(side_effect=sav.QmtHistoryError("协议不匹配"))
                mkt.chart = Mock()
                with self.assertLogs(sav.__name__, level="WARNING") as logs:
                    partial = build_strategy_allocation_view(
                        settings, ctrl, mkt, None, group_id="g1", strategy_id="a"
                    )
                self.assertTrue(partial["available"])
                self.assertIn("协议不匹配", logs.output[0])
                mkt.chart.assert_not_called()
        finally:
            clear_allocation_view_cache()

    def test_account_security_names_projection_and_empty_omission(self):
        gh_root = str((REPO_ROOT / "apps/guanheng").resolve())
        if gh_root not in sys.path:
            sys.path.insert(0, gh_root)
        from guanheng_app.contracts.account import AccountOverview
        from guanheng_app.wt_business_observation import _account_security_names

        catalog_map = {
            "510050.SH": "华夏上证50ETF",
            "159780.SZ": "南方中证科创创业50ETF",
            "510300.SH": "华泰柏瑞沪深300ETF",
        }
        securities = SimpleNamespace(available=True, name=lambda sym: catalog_map.get(sym))
        body = {
            "groups": {
                "position": {
                    "rows": [
                        {"identity": {"m_strInstrumentID": "510050", "m_strExchangeID": "SH"}},
                        {"identity": {"m_strInstrumentID": "159780", "m_strExchangeID": "SZ"}},
                        {"identity": {"wt_symbol": "SSE.ETF.510300"}},
                        {"identity": {"m_strInstrumentID": "999999", "m_strExchangeID": "SH"}},
                    ]
                }
            }
        }
        self.assertEqual(_account_security_names(body, securities), catalog_map)
        self.assertEqual(_account_security_names(body, None), {})

        overview = AccountOverview(
            status="unavailable",
            trade_date={"availability": "unknown"},
            groups={},
            reason="test",
        )
        self.assertNotIn("security_names", overview.model_dump(mode="json"))

    def test_qmt_market_caches_dynamic_profile_and_retries_unavailable(self):
        gh_root = str((REPO_ROOT / "apps/guanheng").resolve())
        if gh_root not in sys.path:
            sys.path.insert(0, gh_root)
        from datetime import date, datetime, timezone
        from threading import Lock
        from time import monotonic, time_ns
        import grpc
        from guanheng_app import qmt_market as qm_mod
        from guanheng_app.qmt_market import QmtMarket

        class UnavailableError(grpc.RpcError):
            def code(self):
                return grpc.StatusCode.UNAVAILABLE

        calls = {"runtime": 0, "snapshot": 0}
        now_ms = time_ns() // 1_000_000
        info = SimpleNamespace(
            api_version=2,
            role="business",
            process_generation="gen-1",
            server_time_ms=now_ms,
            HasField=lambda _: False,
            operations=["GetSnapshot", "QueryBars", "GetTradingDays"],
            calendar_coverage={"SH": SimpleNamespace(first_day=20250101, last_day=20261231)},
        )

        def get_runtime(_req, timeout):
            calls["runtime"] += 1
            return info

        def get_snapshot(_req, timeout):
            calls["snapshot"] += 1
            if calls["snapshot"] == 1:
                raise UnavailableError()
            return SimpleNamespace(
                ticks=[
                    SimpleNamespace(
                        instrument=SimpleNamespace(stock_code="510050.SH"),
                        last=2.84,
                        time_ms=now_ms - 5000,
                        trading_day=int(datetime.fromtimestamp((now_ms - 5000) / 1000, qm_mod.SH).strftime("%Y%m%d")),
                        open=2.83,
                        high=2.85,
                        low=2.82,
                        previous_close=2.83,
                        volume=1000,
                        bids=SimpleNamespace(levels=[]),
                        asks=SimpleNamespace(levels=[]),
                    )
                ]
            )

        market = QmtMarket.__new__(QmtMarket)
        market.grpc = grpc
        market.timeout = 15.0
        market.dynamic = True
        market.coverage = {}
        market.history_supported = market.snapshot_supported = False
        market._profile_lock = Lock()
        market._profile_until = 0.0
        market.reference_pb = SimpleNamespace(RuntimeInfoRequest=lambda: object())
        market.reference = SimpleNamespace(GetRuntimeInfo=get_runtime)
        market.market_pb = SimpleNamespace(GetSnapshotRequest=lambda **kw: SimpleNamespace(**kw))
        market.market = SimpleNamespace(GetSnapshot=get_snapshot)

        # First call fetches profile once; UNAVAILABLE retries without invalidating _profile_until
        res = market.quote("510050.SH", monotonic() + 10)
        self.assertTrue(res["data_available"])
        self.assertEqual(calls["snapshot"], 2)
        self.assertEqual(calls["runtime"], 1)
        res2 = market.quote("510050.SH", monotonic() + 10)
        self.assertTrue(res2["data_available"])
        self.assertEqual(calls["runtime"], 1)
        res3 = market.quote("510050.SH", monotonic() + 10)
        self.assertTrue(res3["data_available"])
        self.assertEqual(calls["runtime"], 1)


if __name__ == "__main__":
    unittest.main()
