"""隔离 wtpy CTA 上下文，验证原始数据、目标和模拟时钟经适配后保持同义。"""
from datetime import timedelta
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[3]
EXAMPLE = ROOT / "strategies/strategy_v1_wtpy"
sys.path.insert(0, str(EXAMPLE))

from guanheng_strategy_core.models import observation_close_at
from guanheng_strategy_v1 import RetainedHistoricalModel, RetainedInput, SYMBOLS, evaluate_historical_model
from guanheng_strategy_v1.role_profile import KC_SYMBOL
from daily_sample import DiagnosticLoader, read_reference
from resonance import ResonanceStrategy
from run_backtest import HistorySmoke, load_config


class ReplayContext:
    """本测试只有一个收盘切片；实际仓位、模拟盈亏与目标投影分开提供。"""
    is_backtest = True

    def __init__(self, series, day):
        self.series = series
        self.day = day
        self.minute = 1500
        self.targets = {}
        self.userdata = {}

    def stra_get_date(self):
        return self.day

    def stra_get_time(self):
        return self.minute

    def stra_get_bars(self, symbol, period, count, isMain=False):
        values = [row for row in self.series[symbol] if row["date"] <= self.day]
        return SimpleNamespace(ndarray=values[-count:]) if values else None

    def stra_get_position(self, symbol, valid=False):
        return 0

    def stra_get_first_entrytime(self, symbol):
        return 0

    def stra_get_last_entrytime(self, symbol):
        return 0

    def stra_get_all_position(self):
        return self.targets

    def stra_get_fund_data(self, flag):
        return 0

    def stra_get_price(self, symbol):
        return self.stra_get_bars(symbol, "d1", 1).ndarray[-1]["close"]

    def stra_sub_bar_events(self, symbol, period):
        pass

    def user_load_data(self, key, default, dtype):
        return self.userdata.get(key, default)

    def user_save_data(self, key, value):
        self.userdata[key] = value

    def stra_set_position(self, symbol, qty, tag):
        self.targets[symbol] = qty


def retained_fixture():
    archived = ROOT / "strategies/strategy_v1_wtpy/model_examples/INPUT.json"
    raw = json.loads(archived.read_text("utf-8").replace("589000.SH", KC_SYMBOL))["cases"][1]["request"]
    raw["cycles"] = [dict(symbol=s, status="flat", quantity=0, source_sha256="1" * 64) for s in SYMBOLS]
    raw["previous_exits"] = []
    request = RetainedInput.from_dict(raw)
    close = observation_close_at(request.analysis.basis_date)
    raw.update(decision_cutoff=close.isoformat(), cycles_captured_at=close.isoformat(),
               cycles_valid_until=(close + timedelta(seconds=1)).isoformat())
    model = RetainedHistoricalModel(request.history.source_revision, request.history.factor_revision,
                                    request.analysis.basis_date, request.current_view.received_at)
    value = dict(request=raw, model={
        "dataset_sha256": model.dataset_sha256, "factor_sha256": model.factor_sha256,
        "basis_date": model.basis_date.isoformat(), "received_at": model.received_at.isoformat()},
        policy={"initial_capital_cny": "1000000", "capital_source": "fixture"},
        fee_reserve_cny="0", fee_source="simulated", market_manifest_source="synthetic-history",
        volume_unit="lot")
    series = {}
    for row in request.history.observations:
        symbol = ("SSE" if row.symbol.endswith(".SH") else "SZSE") + ".ETF." + row.symbol[:6]
        series.setdefault(symbol, []).append(dict(date=int(row.trade_date.strftime("%Y%m%d")),
            open=row.open, high=row.high, low=row.low, close=row.close, volume=row.volume * 100, turnover=row.amount))
    return value, series, model


class AdapterTests(unittest.TestCase):
    def test_date_replay_rejects_unaligned_and_future_wt_windows_before_target(self):
        from date_replay import DateReplayStrategy

        day = 20240909
        for other_days in ((20240905, day), (20240906, day, 20240910)):
            with self.subTest(other_days=other_days):
                strategy = DateReplayStrategy(day, day, "100000", "0", .95)
                ctx = ReplayContext({}, day)
                ctx.stra_prepare_bars = lambda *args, **kwargs: None
                altered = next(iter(strategy.mapping.values())) + "-"

                def get_bars(code, period, count):
                    dates = other_days if code == altered else (20240906, day)
                    return SimpleNamespace(ndarray=[dict(date=d, open=1, high=1, low=1,
                        close=1, volume=1000, turnover=1000) for d in dates])

                ctx.stra_get_bars = get_bars
                strategy.on_init(ctx)
                strategy.on_calculate(ctx)
                self.assertRegex(str(strategy.failure), "原价或前复权日期与收盘时点不符")
                self.assertEqual(ctx.targets, {})
                self.assertEqual(strategy.days, [])

    def test_diagnostic_native_buffer_and_filter(self):
        rows = read_reference(EXAMPLE / "synthetic-days.csv")
        loader = DiagnosticLoader("SSE.ETF.510300", rows)
        observed = []
        self.assertFalse(loader.load_final_his_bars("another-code", "d1", None))
        self.assertTrue(loader.load_raw_his_bars("SSE.ETF.510300", "d1",
            lambda bars, count: observed.extend((b.date, b.close, b.vol, b.money) for b in bars[:count])))
        self.assertEqual(observed, [(r["date"], r["close"], r["volume"], r["amount"]) for r in rows])

    def test_smoke_rejects_live_context(self):
        s = HistorySmoke("SSE.ETF.510300")
        s.on_init(SimpleNamespace(is_backtest=False))
        s.on_backtest_end(None)
        with self.assertRaisesRegex(RuntimeError, "回调失败"):
            s.check_end()

    def test_smoke_waits_for_t_plus_one_sellable_position(self):
        strategy = HistorySmoke("SSE.ETF.510300")
        ctx = ReplayContext({}, 0)
        ctx.stra_get_date = lambda: ctx.day
        class Bars(SimpleNamespace):
            def __len__(self):
                return len(self.ndarray)
        ctx.stra_get_bars = lambda *args: Bars(ndarray=[dict(
            date=ctx.day, open=1, high=1, low=1, close=1, volume=100, turnover=100)])
        orders = []
        ctx.stra_set_position = lambda symbol, target, tag: orders.append(target)
        for day, total, sellable, entry in ((20240103,0,0,0), (20240104,100,0,202401041500),
                                            (20240105,100,100,202401041500), (20240108,0,0,0)):
            ctx.day = day
            ctx.stra_get_position = lambda symbol, valid=False: sellable if valid else total
            ctx.stra_get_first_entrytime = lambda symbol: entry
            strategy.calculate(ctx)
            if day == 20240104:
                self.assertEqual(orders, [100])
        self.assertEqual(orders, [100,0])
        self.assertEqual(strategy.summary()['calculated_days'],4)

    def test_single_wtpy_cutoff_matches_domain_targets(self):
        value, series, model = retained_fixture()
        expected = evaluate_historical_model(RetainedInput.from_dict(value["request"]), model).to_dict()
        with TemporaryDirectory() as output:
            config = load_config(EXAMPLE / "example/configbt.json")
            config["replayer"].update(stime=202404220930, etime=202404221500)
            s = ResonanceStrategy(value, config, Path(output))
            ctx = ReplayContext(series, 20240422)
            s.on_init(ctx)
            for symbol, rows in series.items():
                row = rows[-1]
                s.on_bar(ctx, symbol, "d1", dict(row, vol=row["volume"], money=row["turnover"]))
            s.on_calculate(ctx)
            s.on_backtest_end(ctx)
            s.check_end()
            summary = s.summary()
            self.assertEqual(summary["evaluated_days"], 1)
            self.assertEqual(summary["bar_callbacks"], 8)
            record, = json.loads((Path(output) / "decisions.json").read_text())
            self.assertEqual(record["result"]["targets"], expected["targets"])
            self.assertTrue(ctx.userdata)

    def test_future_bar_in_wtpy_input_is_not_consumed(self):
        value, series, _ = retained_fixture()
        with TemporaryDirectory() as output:
            config = load_config(EXAMPLE / "example/configbt.json")
            config["replayer"].update(stime=202404220930, etime=202404221500)
            s = ResonanceStrategy(value, config, Path(output))
            ctx = ReplayContext(series, 20240422)
            s.on_init(ctx)
            # 模拟加载器在策略当前时刻多返回一天，必须保留首错且没有 setter。
            first = next(iter(series.values()))
            first.append(dict(first[-1], date=20240423))
            ctx.stra_get_bars = lambda code, period, count, **kw: SimpleNamespace(ndarray=series[code])
            s.on_calculate(ctx)
            self.assertIsNotNone(s.failure)
            self.assertEqual(ctx.targets, {})
