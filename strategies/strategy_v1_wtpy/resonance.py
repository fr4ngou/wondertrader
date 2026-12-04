"""把 wtpy CTA 的模拟账户和历史行情接给共振 1.2.2 原回测会话。"""
import json
from hashlib import sha256
from pathlib import Path

from guanheng_strategy_v1 import STRATEGY_ID, STRATEGY_VERSION
from guanheng_wt_runtime.retained_replay import RetainedBacktestSession, RetainedReplayInput
from guanheng_wt_runtime.strategy_porter import BacktestConfig
from guanheng_wt_runtime.strategy_replay_facts import SessionError, admit_native_files
from guanheng_strategy_native.wtpy_port import CheckedStrategy, WtpyPort


class WtpyReplay(RetainedBacktestSession):
    """使用原有 _initialize、_calculate 和财务规则，只替换持有原生句柄的适配层。"""

    def prepare(self, config, root, name):
        replay = config["replayer"]
        base = replay["basefiles"]
        spec = BacktestConfig(root, root / "outputs_bt", root / "storage",
                              Path(base["session"]), Path(base["commodity"]), Path(base["contract"]),
                              Path(base["holiday"]), Path(replay["fees"]), replay["stime"], replay["etime"], name)
        if (spec.end != self._days[-1] * 10000 + 1500 or spec.start // 10000 not in self._days
                or spec.start % 10000 > 1500):
            raise SessionError("回放日期须落在本次冻结输入内并覆盖末日收盘")
        _, files = admit_native_files(self._mapping, spec)
        frozen = root / "basefiles"
        frozen.mkdir()
        for key, content in files.items():
            (frozen / (key + ".json")).write_bytes(content)
        for key, name_on_disk in (("session", "sessions"), ("commodity", "commodities"),
                                  ("contract", "contracts"), ("holiday", "holidays")):
            base[key] = str(frozen / (name_on_disk + ".json"))
        replay["fees"] = str(frozen / "fees.json")
        self._native_fees = json.loads(files["fees"])
        self._native_fee_source = "original-WT-fees:" + sha256(files["fees"]).hexdigest()
        self._session_id = sha256((self._input_id + str(root)).encode("utf-8")).hexdigest()
        self.expected_days = tuple(day for day in self._days[1:] if day >= spec.start // 10000)

    def start(self, context):
        self._started = True
        self._porter = WtpyPort(context, self._mapping.values(), self._inputs.volume_unit)
        self._initialize(self._porter)

    def calculate(self, context):
        if self._porter.context is not context:
            raise SessionError("wtpy 回测上下文发生变化")
        self._calculate(self._porter, context.stra_get_date(), context.stra_get_time())

    def bar(self, context, symbol, period, row):
        if self._porter.context is not context:
            raise SessionError("wtpy K 线回调来自其他上下文")
        self._on_bar(self._porter, symbol, period, self._porter.daily_bar(row, row["vol"], row["money"]))

    def finish(self, root):
        if not self._records or tuple(r["trading_date"] for r in self._records) != self.expected_days:
            raise SessionError("回放未覆盖冻结窗口中的全部预期交易日")
        decisions = sum(r["result"] is not None for r in self._records)
        if not decisions:
            raise SessionError("回测只触发预热，未成功运行完整策略求值")
        with (root / "decisions.json").open("x", encoding="utf-8") as stream:
            json.dump(self._records, stream, ensure_ascii=False, allow_nan=False)
        return dict(strategy_id=STRATEGY_ID, strategy_version=STRATEGY_VERSION,
                    initial_capital_cny=self._inputs.policy.initial_capital_cny, first_day=self.expected_days[0],
                    last_day=self.expected_days[-1], calculated_days=len(self._records),
                    evaluated_days=decisions, bar_callbacks=self._bar_count, historical_model=self._inputs.model.scope,
                    execution_qualified=False)


class ResonanceStrategy(CheckedStrategy):
    def __init__(self, frozen, config, root):
        super().__init__("resonance_v1")
        self.root = root
        self.replay = WtpyReplay(RetainedReplayInput.from_dict(frozen))
        self.replay.prepare(config, root, self.name())

    def initialize(self, context):
        self.replay.start(context)

    def calculate(self, context):
        self.replay.calculate(context)

    def on_bar(self, context, stdCode, period, newBar):
        self.dispatch(self.replay.bar, context, stdCode, period, newBar)

    def summary(self):
        return self.replay.finish(self.root)
