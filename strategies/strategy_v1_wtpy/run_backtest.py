"""通过 wtpy 的同步回测入口验收 QMT 历史，或回放八 ETF 策略。"""
import argparse
import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path

from wtpy import EngineType, WtBtEngine

from callbacks import CheckedStrategy
from daily_sample import DiagnosticLoader, FIELDS, daily_row, parse_reference
from result_archive import publish_result


class HistorySmoke(CheckedStrategy):
    """首个收盘设置模拟买入，在持仓实际出现后设为零，核对后续模拟平仓。"""

    def __init__(self, symbol):
        super().__init__("qmt_history_smoke")
        self.symbol = symbol
        self.observed = []
        self.bought = self.sold = False

    def initialize(self, context):
        context.stra_prepare_bars(self.symbol, "d1", 2, isMain=True)

    def calculate(self, context):
        day = context.stra_get_date()
        bars = context.stra_get_bars(self.symbol, "d1", 2)
        if bars is None or not len(bars):
            raise RuntimeError("WT 未交付历史日线")
        dates = tuple(int(row["date"]) for row in bars.ndarray)
        if (dates[-1] != day or dates != tuple(sorted(set(dates)))
                or self.observed and day <= self.observed[-1]["date"]):
            raise RuntimeError("K 线日期与回放时钟不一致")
        latest = bars.ndarray[-1]
        observed = daily_row(day, [latest[key] for key in ("open", "high", "low", "close", "volume", "turnover")])
        qty = context.stra_get_position(self.symbol)
        entry = context.stra_get_first_entrytime(self.symbol)
        if not self.observed:
            if qty or entry:
                raise RuntimeError("回测应从空仓启动")
            context.stra_set_position(self.symbol, 100, "history-buy")
        elif entry and qty == 100 and not self.bought and context.stra_get_position(self.symbol, True) == qty:
            # T+1 冻结期间目标清零会被原生回放器拒绝，在可卖份额解冻后提交。
            self.bought = True
            context.stra_set_position(self.symbol, 0, "history-sell")
        elif self.bought and not entry and qty == 0:
            self.sold = True
        self.observed.append(observed)

    def summary(self):
        if not (self.bought and self.sold):
            raise RuntimeError("当前回放窗口未观察到完整的模拟买入和平仓")
        return dict(first_day=self.observed[0]["date"], last_day=self.observed[-1]["date"], calculated_days=len(self.observed))


def absolute_file(parent, name):
    return str((parent / name).resolve(strict=True))


def load_config(path):
    import yaml
    value = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    replayer = value["replayer"]
    for key, name in tuple(replayer["basefiles"].items()):
        if name:
            replayer["basefiles"][key] = ([absolute_file(path.parent, n) for n in name]
                                         if isinstance(name, list) else absolute_file(path.parent, name))
    replayer["fees"] = absolute_file(path.parent, replayer["fees"])
    return value


def count_rows(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.reader(stream)
        if not next(rows, None):
            raise RuntimeError("缺少回测输出表头 " + path.name)
        return sum(1 for row in rows if row)


def public_decisions(records):
    """从八 ETF 的私有完整回放记录选出供归档展示的逐日策略事实。"""
    for record in records:
        row = {key: record[key] for key in ("trading_date", "minute", "status", "reason")}
        result = record["result"]
        if result is not None:
            for key in ("targets", "exit_paths", "next_exits", "holding_days", "diagnostics"):
                row[key] = result[key]
        yield row


def history_provenance(args, replayer, reference, frozen, frozen_input, reference_hash, fees_hash):
    """区分实际数据来源和传输接口，加载器中的凭据及本机路径不进入归档。"""
    if args.callback_diagnostic:
        kind = "local_csv"
    else:
        kind = getattr(args, "history_origin", "unspecified")
    if frozen_input is not None:
        parameters = dict(frozen_input["request"]["configuration"])
        parameters["analysis_adjustment"] = frozen_input["request"]["analysis"]["adjustment"]
        parameters["volume_unit"] = frozen_input.get("volume_unit", "share")
        parameters["fee_reserve_cny"] = frozen_input["fee_reserve_cny"]
        snapshot = hashlib.sha256(frozen).hexdigest()
    else:
        parameters = {"symbol": args.symbol, "period": "d1", "entry_quantity": 100}
        snapshot = reference_hash
    start = end = None
    if args.callback_diagnostic:
        start, end = reference[0]["date"], reference[-1]["date"]
    else:
        loader = replayer["history_loader"]
        if "window_start_ms" in loader and "window_end_ms" in loader:
            # Loader 的末端为毫秒开区间，回执展示其实际包含的最后一个本地日期。
            zone = timezone(timedelta(hours=8))
            start = int(datetime.fromtimestamp(loader["window_start_ms"] / 1000, zone).strftime("%Y%m%d"))
            end = int(datetime.fromtimestamp((loader["window_end_ms"] - 1) / 1000, zone).strftime("%Y%m%d"))
    return dict(kind=kind, snapshot_sha256=snapshot, adjustment="none", history_start=start, history_end=end,
                fees_sha256=fees_hash, parameters=parameters)


def verify_porter(built_porter):
    from wtpy.wrapper.PlatformHelper import PlatformHelper
    from importlib.util import find_spec
    wrapper = Path(find_spec("wtpy.wrapper.WtBtWrapper").origin).parent
    library = wrapper / PlatformHelper.getModule("WtBtPorter")
    expected_hash = hashlib.sha256(built_porter.read_bytes()).hexdigest()
    if hashlib.sha256(library.read_bytes()).hexdigest() != expected_hash:
        raise ValueError("当前 wtpy 环境所加载的 WtBtPorter 与指定构建不一致")
    return expected_hash


def run_cta_engine(root, config, log, strategy, diagnostic=None):
    """同步运行一个独立 CTA 回测并传播原生回调中的异常。"""
    engine = WtBtEngine(EngineType.ET_CTA, logCfg=log, outDir=str(root / "outputs_bt"))
    try:
        engine.init_with_config(str(root), config)
        if diagnostic is not None:
            engine.set_extended_data_loader(diagnostic, bAutoTrans=False)
        engine.commitBTConfig()
        engine.set_cta_strategy(strategy)
        engine.run_backtest(bAsync=False)
    finally:
        engine.release_backtest()
    strategy.check_end()


def run(args):
    config = load_config(args.config.resolve(strict=True))
    replayer = config["replayer"]
    config["env"]["mocker"] = "cta"
    # 纯 CSV 回调回测由扩展加载器供数；无需加载磁盘数据存储插件。
    replayer.update(stime=args.start, etime=args.end, tick=False, mode="csv" if args.callback_diagnostic else "wtp")
    reference_raw = args.source_bars.read_bytes() if args.source_bars else None
    reference = parse_reference(reference_raw) if reference_raw is not None else None
    reference_hash = hashlib.sha256(reference_raw).hexdigest() if reference_raw is not None else None
    if args.callback_diagnostic and (args.retained or reference is None or args.loader or replayer.get("history_loader")):
        raise ValueError("回调诊断仅接受单证券源 CSV 和没有外部加载器的 WT 配置")
    if args.loader:
        loader = json.loads(args.loader.read_text(encoding="utf-8-sig"))
        if loader.get("source") != "qmt_proxy":
            raise ValueError("外部历史配置需要 source=qmt_proxy")
        replayer["history_loader"] = loader
    elif not args.callback_diagnostic and replayer.get("history_loader", {}).get("source") != "qmt_proxy":
        raise ValueError("需要配置 QMT 历史加载器")
    if replayer.get("his_tick") or replayer.get("tick"):
        raise ValueError("此日线用例仅启用 K 线回放")
    if args.end <= args.start:
        raise ValueError("回测结束必须晚于开始")
    root = args.output.resolve()
    archive_root = getattr(args, "archive_root", None)
    if archive_root is not None:
        archive_root = archive_root.resolve()
        if not args.retained:
            capital = getattr(args, "initial_capital_cny", None)
            if capital is None or not Decimal(capital).is_finite() or Decimal(capital) <= 0:
                raise ValueError("单 ETF 发布报告时请用 --initial-capital-cny 指定正数模拟初始本金")
        if root.is_relative_to(archive_root) or archive_root.is_relative_to(root):
            raise ValueError("归档目录与私有运行目录须相互独立")
    frozen = args.retained.read_bytes() if args.retained else None
    frozen_input = json.loads(frozen) if frozen is not None else None
    log = str(args.log.resolve(strict=True))
    expected_hash = verify_porter(args.built_porter)
    root.mkdir(parents=True, exist_ok=False)
    prior = Path.cwd()
    try:
        os.chdir(root)
        (root / "storage").mkdir()
        replayer["store"] = {"path": str(root / "storage")}
        replayer["path"] = str(root / "storage")
        if frozen is None:
            strategy = HistorySmoke(args.symbol)
        else:
            from resonance import ResonanceStrategy
            strategy = ResonanceStrategy(frozen_input, config, root)
        fees_hash = hashlib.sha256(Path(replayer["fees"]).read_bytes()).hexdigest()
        diagnostic = DiagnosticLoader(args.symbol, reference) if args.callback_diagnostic else None
        run_cta_engine(root, config, log, strategy, diagnostic)
        if args.callback_diagnostic and not diagnostic.calls:
            raise RuntimeError("回放没有调用 wtpy 历史回调")
        if frozen is None:
            with (root / "observed-bars.csv").open("x", encoding="utf-8", newline="") as stream:
                writer = csv.DictWriter(stream, fieldnames=FIELDS)
                writer.writeheader()
                writer.writerows(strategy.observed)
            if reference is not None:
                expected = [row for row in reference if args.start <= row["date"] * 10000 + 1500 <= args.end]
                if expected != strategy.observed:
                    raise RuntimeError("策略可见日线与独立对照样本不一致，详见 observed-bars.csv")
        result = strategy.summary()
        output = root / "outputs_bt" / strategy.name()
        funds, trades = (count_rows(output / (name + ".csv")) for name in ("funds", "trades"))
        if funds == 0 or frozen is None and trades < 2:
            raise RuntimeError("资金曲线或模拟成交记录不完整")
        result.update(porter_sha256=expected_hash, funds_rows=funds, trades_rows=trades,
                      strategy=strategy.name(), source="wtpy_callback" if args.callback_diagnostic else "qmt_proxy",
                      compared_source_rows=len(strategy.observed) if frozen is None and reference is not None else None)
        if archive_root is not None:
            if frozen is None:
                result.update(strategy_id=strategy.name(), strategy_version="1", initial_capital_cny=capital)
                display_name = "单 ETF 历史通道策略"
                days = [row["date"] for row in strategy.observed]
                decisions = None
            else:
                display_name = "八 ETF 共振"
                days = strategy.replay.expected_days
                decisions = public_decisions(json.loads((root / "decisions.json").read_bytes()))
            provenance = history_provenance(args, replayer, reference, frozen, frozen_input, reference_hash, fees_hash)
            result["provenance"] = provenance
            archive = publish_result(
                archive_root, output, strategy_id=result["strategy_id"], strategy_version=result["strategy_version"],
                strategy_name=strategy.name(), display_name=display_name, start=args.start, end=args.end,
                initial_capital_cny=result["initial_capital_cny"], porter_sha256=expected_hash, source=result["source"],
                provenance=provenance, expected_days=days, expected_counts={"funds.csv": funds, "trades.csv": trades},
                decisions=decisions)
            print("ARCHIVE", archive)
        (root / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print("PASS", root / "result.json")
    finally:
        os.chdir(prior)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path, help="带证券基础资料的 WT 回测 YAML/JSON")
    parser.add_argument("--loader", type=Path, help="可选，单独保存的 replayer.history_loader 对象 JSON")
    parser.add_argument("--source-bars", type=Path, help="相同证券、口径及窗口的独立日线 CSV")
    parser.add_argument("--callback-diagnostic", action="store_true", help="只验证 wtpy 原生回调，读取 --source-bars")
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument("--built-porter", required=True, type=Path, help="这次实际构建的 WtBtPorter DLL/SO")
    parser.add_argument("--output", required=True, type=Path, help="本次运行使用的新目录")
    parser.add_argument("--archive-root", type=Path, help="可选，向观衡发布本次完整回测的根目录")
    parser.add_argument("--initial-capital-cny", help="单 ETF 归档时声明的模拟初始本金（元）")
    parser.add_argument("--history-origin", choices=("qmt_terminal", "local_archive", "unspecified"),
                        default="unspecified", help="Proxy 所连接的行情来源；CSV 回调诊断自动标识")
    parser.add_argument("--start", required=True, type=int)
    parser.add_argument("--end", required=True, type=int)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--symbol", default="SSE.ETF.510300", help="单 ETF 日线通道验证")
    group.add_argument("--retained", type=Path, help="八 ETF 策略原始的 guanheng.retained-replay-input.v1 JSON")
    run(parser.parse_args())
