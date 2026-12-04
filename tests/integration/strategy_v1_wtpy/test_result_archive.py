"""核对任意 wtpy 策略归档的表头、公开决策、来源声明和原子发布。"""
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "strategies"))
from wtpy_backtest_archive import publish_result


class ResultArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.native = Path(self.temp.name) / "native"
        self.public = Path(self.temp.name) / "archive"
        self.native.mkdir()
        self.funds = self.native / "funds.csv"
        self.trades = self.native / "trades.csv"
        self.funds.write_bytes(b"date,closeprofit,positionprofit,dynbalance,fee\r\n"
                               b"20240415,0.00,0.00,0.00,0.00\r\n20240416,0.00,0.00,-0.50,0.50\r\n")
        self.trades.write_bytes(b"code,time,direct,action,price,qty,tag,fee,barno\r\n"
                                b"SSE.ETF.510300,202404161500,LONG,OPEN,1.0000,100,rr,0.50,1\r\n")
        self.metadata = dict(
            strategy_id="ordinary-etf", strategy_version="1", strategy_name="example", display_name="普通策略",
            initial_capital_cny="10000", source="wtpy_callback", porter_sha256="b" * 64,
            provenance=dict(kind="local_csv", snapshot_sha256="a" * 64, adjustment="none",
                            history_start=20240412, history_end=20240416, fees_sha256="c" * 64,
                            parameters={"target": 100}), expected_counts={"funds.csv": 2, "trades.csv": 1})

    def publish(self):
        return publish_result(self.public, self.native, **self.metadata, start=202404150930, end=202404161500,
                              expected_days=(20240415, 20240416))

    def test_exact_reports_are_independent_and_byte_identical(self):
        (self.native / "private.json").write_text("private", encoding="utf-8")
        first, second = self.publish(), self.publish()
        self.assertNotEqual(first, second)
        self.assertRegex(first.name, "^[a-f0-9]{32}$")
        receipt = json.loads((first / "wtpy-completed.json").read_bytes())
        self.assertEqual(set(p.name for p in first.iterdir()), {"wtpy-completed.json", "funds.csv", "trades.csv"})
        self.assertEqual(receipt["schema"], "guanheng.wtpy-backtest-archive.v2")
        self.assertEqual(receipt["run_id"], first.name)
        self.assertEqual(receipt["initial_capital_cny"], "10000")
        for file, count in ((self.funds, 2), (self.trades, 1)):
            native = file.read_bytes()
            self.assertEqual((first / file.name).read_bytes(), native)
            self.assertEqual(receipt["files"][file.name], dict(rows=count, sha256=hashlib.sha256(native).hexdigest()))

    def test_empty_trade_table_is_a_completed_run(self):
        self.trades.write_bytes(self.trades.read_bytes().splitlines(keepends=True)[0])
        self.metadata["expected_counts"]["trades.csv"] = 0
        archive = self.publish()
        self.assertEqual(json.loads((archive / "wtpy-completed.json").read_bytes())["files"]["trades.csv"]["rows"], 0)

    def test_rejects_missing_day_invalid_record_and_wrong_count_without_partial_publication(self):
        good_funds, good_trades = self.funds.read_bytes(), self.trades.read_bytes()
        for funds, trades in (
                (good_funds.splitlines(keepends=True)[0], good_trades),
                (good_funds.replace(b"20240416", b"20240415"), good_trades),
                (good_funds.replace(b"-0.50", b"NaN"), good_trades),
                (good_funds, good_trades.replace(b"202404161500", b"202404161560")),
                (good_funds, good_trades.replace(b"20240416", b"20240417")),
                (good_funds, good_trades.replace(b",1.0000,", b",0,")),
                (good_funds, good_trades.replace(b",100,", b",-1,")),
                (good_funds, good_trades.replace(b",0.50,", b",-0.50,")),
                (good_funds, good_trades.splitlines(keepends=True)[0]),
                (good_funds, good_trades.replace(b",barno", b"")),
                (good_funds, None)):
            with self.subTest(funds=funds, trades=trades):
                self.funds.write_bytes(funds)
                if trades is None:
                    self.trades.unlink()
                else:
                    self.trades.write_bytes(trades)
                with self.assertRaises((ValueError, FileNotFoundError)):
                    self.publish()
                self.assertEqual(list(self.public.iterdir()), [])

    def test_optional_outputs_and_decisions_include_proof_only_when_available(self):
        self.metadata["decisions"] = [dict(trading_date=20240415, targets={"510300.SH": 0.5})]
        positions = self.native / "positions.csv"
        positions.write_bytes(b"date,code,volume,closeprofit,dynprofit\n20240415,SSE.ETF.510300,-100,0,22.5\n")
        signals = self.native / "signals.csv"
        signals.write_text("code,target,sigprice,gentime,usertag\n")
        archive = self.publish()
        receipt = json.loads((archive / "wtpy-completed.json").read_bytes())
        self.assertEqual(receipt["display_name"], "普通策略")
        self.assertEqual(receipt["provenance"], self.metadata["provenance"])
        self.assertEqual(receipt["files"]["signals.csv"]["rows"], 0)
        self.assertNotIn("closes.csv", receipt["files"])
        self.assertEqual((archive / "positions.csv").read_bytes(), positions.read_bytes())
        raw = (archive / "decisions.json").read_bytes()
        self.assertEqual(receipt["files"]["decisions.json"], dict(rows=1, sha256=hashlib.sha256(raw).hexdigest()))
        self.assertEqual(json.loads(raw), self.metadata["decisions"])

    def test_rejects_invalid_optional_tables_or_unknown_private_provenance_fields(self):
        signals = self.native / "signals.csv"
        signals.write_text("code,target,sigprice,gentime,usertag\nETF,1,4,20240415093099100,bad\n")
        with self.assertRaises(ValueError):
            self.publish()
        self.assertEqual(list(self.public.iterdir()), [])
        signals.unlink()
        self.metadata["provenance"]["loader_path"] = "/private/loader.json"
        with self.assertRaisesRegex(ValueError, "公开参数"):
            self.publish()
        self.assertEqual(list(self.public.iterdir()), [])

    def test_unavailable_snapshots_and_empty_decisions(self):
        self.metadata["provenance"].update(kind="unspecified", history_start=None, history_end=None,
                                           fees_sha256=None, snapshot_sha256=None)
        archive = self.publish()
        self.assertNotIn("decisions.json", json.loads((archive / "wtpy-completed.json").read_bytes())["files"])
        self.metadata["decisions"] = []
        second = self.publish()
        self.assertEqual(json.loads((second / "wtpy-completed.json").read_bytes())["files"]["decisions.json"]["rows"], 0)
