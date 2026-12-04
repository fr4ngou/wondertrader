"""在带 WtBtPorter 的 wtpy 环境运行，逐项对照冻结原版策略的执行记录。"""
import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests/integration/original_native/fixtures"
BASE = ROOT / "strategies/strategy_v1_wtpy/example"
ENTRY = ROOT / "strategies/strategy_original/run.py"


class Preparation(unittest.TestCase):
    def test_frozen_reference_and_snapshot_form_a_daily_input(self):
        from guanheng_wt_runtime.original_native_contracts import _digest, normalize_input

        fixture = json.loads((FIXTURES / "cash-wt-input.json").read_bytes())
        snapshot = {"daily": {code: [dict(date=bar["date"], open_price=bar["open"], high_price=bar["high"],
                                          low_price=bar["low"], close_price=bar["close"], volume=bar["volume"],
                                          amount=bar["amount"]) for bar in bars]
                               for code, bars in fixture["history"].items()},
                    "source": {"price_basis": fixture["price_basis"]}}
        report = fixture["reference_report"]
        report["input_sha256"] = _digest(snapshot, original=True)
        with TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "source.json").write_text(json.dumps(snapshot), encoding="utf-8")
            (path / "signals.json").write_text(json.dumps(report), encoding="utf-8")
            command = [sys.executable, "-B", str(ENTRY), "prepare", "--input", str(path / "source.json"),
                       "--reference-report", str(path / "signals.json"), "--output", str(path / "wt.json")]
            subprocess.run(command, check=True, capture_output=True, timeout=30)
            frozen = normalize_input(json.loads((path / "wt.json").read_bytes()))
            self.assertEqual(frozen["history"], fixture["history"])
            self.assertEqual(frozen["reference_report"], report)


def synthetic_opening(base):
    from guanheng_wt_runtime.original_native_contracts import (
        DAY_CLOSE, OPEN_MAP, OPEN_MATCH, OPEN_QUOTE, OPEN_VERSION, _digest,
    )

    value = json.loads((FIXTURES / "cash-wt-input.json").read_bytes())
    value["strategy"]["strategy_version"] = OPEN_VERSION
    value.update(execution_map=OPEN_MAP, fee_mode="turnover", fee_reserve_cny="0.01")
    calendar = value["calendar"]
    contracts = json.loads((base / "contracts.json").read_bytes())
    history, minutes = {}, {}
    for code in OPEN_MAP.values():
        exchange = "SZSE" if code.startswith("1") else "SSE"
        contracts[exchange][code] = dict(code=code, exchg=exchange, product="ETF", name=code)
        rows = [dict(date=day, open=10, high=10, low=10, close=10, volume=1000, amount=10000)
                for day in calendar]
        history[code] = rows
        minutes[code] = [dict(row, minute=clock) for row in rows
                         for clock in (OPEN_QUOTE, OPEN_MATCH, DAY_CLOSE)]
    (base / "contracts.json").write_text(json.dumps(contracts), encoding="utf-8")
    value.update(history=history, opening_bars=minutes)
    report = value["reference_report"]
    report["portfolio"]["history"] = [{"date": day} for day in calendar]
    report["trades_by_code"] = {code: [] for code in OPEN_MAP}
    report["trades_by_code"]["589680"] = [
        dict(action="BUY", date=calendar[0], price=10, reason="synthetic buy"),
        dict(action="SELL", date=calendar[1], price=10, reason="synthetic sell"),
    ]
    value["reference_report_sha256"] = _digest(report, original=True)
    return value


@unittest.skipUnless(os.environ.get("WTPY_TEST_PORTER"), "真实引擎对照需指定 WTPY_TEST_PORTER")
class OriginalWtpyExecution(unittest.TestCase):
    def replay(self, frozen, base, work):
        inp = work / "input.json"
        inp.write_text(json.dumps(frozen), encoding="utf-8")
        runner = [sys.executable, "-B"]
        if os.name == "nt":
            runner += [str(ROOT / "src/QmtAdapters/wtpy_windows.py"), "--porter", os.environ["WTPY_TEST_PORTER"]]
            if os.environ.get("WTPY_TEST_DLL_DIR"):
                runner += ["--dll-dir", os.environ["WTPY_TEST_DLL_DIR"]]
        cmd = [*runner, str(ENTRY), "run", "--input", str(inp), "--basefiles", str(base),
               "--log", str(ROOT / "dist/WtBtRunner/logcfgbt.yaml"),
               "--built-porter", os.environ["WTPY_TEST_PORTER"], "--output", str(work / "run"),
               "--archive-root", str(work / "archive")]
        result = subprocess.run(cmd, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, (result.stdout + result.stderr).decode(errors="replace"))
        receipt, = (work / "archive").glob("*/wtpy-completed.json")
        receipt = json.loads(receipt.read_bytes())
        records = json.loads((work / "run/decisions.json").read_bytes())
        self.assertEqual(receipt["files"]["decisions.json"]["rows"], len(records))
        return records

    def test_daily_execution_matches_frozen_native_fixtures(self):
        for kind in ("manual", "cash"):
            with self.subTest(kind=kind), TemporaryDirectory() as tmp:
                actual = self.replay(json.loads((FIXTURES / f"{kind}-wt-input.json").read_bytes()), BASE, Path(tmp))
                expected = json.loads((FIXTURES / f"{kind}-wt-report.json").read_bytes())["records"]
                for row in [*expected, *actual]:
                    # 会话身份包含实际构建与本次运行目录。
                    self.assertTrue(row["capture"].pop("session_id"))
                self.assertEqual(actual, expected)

    def test_opening_signal_maps_to_execution_etf_and_next_day_fills(self):
        with TemporaryDirectory() as tmp:
            work = Path(tmp)
            base = work / "basefiles"
            shutil.copytree(BASE, base)
            frozen = synthetic_opening(base)
            records = self.replay(frozen, base, work)
            self.assertEqual([r["signals"] for r in records[:2]],
                             [[dict(code="589680", **signal)] for signal in
                              frozen["reference_report"]["trades_by_code"]["589680"]])
            native = work / "run/outputs_bt/original_wtpy"
            with (native / "trades.csv").open(encoding="utf-8-sig", newline="") as stream:
                trades = list(csv.DictReader(stream))
            self.assertEqual([(r["code"], r["time"], r["action"]) for r in trades], [
                ("SSE.ETF.588230", "202401030932", "OPEN"), ("SSE.ETF.588230", "202401040932", "CLOSE")])
            self.assertEqual(trades[0]["qty"], trades[1]["qty"])


if __name__ == "__main__":
    unittest.main()
