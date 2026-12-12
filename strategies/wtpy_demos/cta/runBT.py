from argparse import ArgumentParser
from contextlib import ExitStack
from datetime import date
from pathlib import Path
import json
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backtest_paths import backtest_run
from market_data import configure_backtest

from wtpy import EngineType, WtBtEngine
from strategy import create_strategy


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument('--start', type=date.fromisoformat)
    parser.add_argument('--end', type=date.fromisoformat)
    parser.add_argument("--settings", type=Path)
    parser.add_argument('--stubs', type=Path)
    parser.add_argument('--client', type=Path)
    parser.add_argument('--adapters', type=Path, default=Path(__file__).resolve().parents[3]/'src/QmtAdapters')
    args = parser.parse_args()
    if args.client:
        args.client = args.client.resolve(strict=True)
    if args.stubs:
        args.stubs = args.stubs.resolve(strict=True)
    values = json.loads(args.settings.read_bytes()) if args.settings else None
    if bool(args.start) != bool(args.end) or args.start and args.start > args.end:
        parser.error('请同时提供有效的起止日期')
    os.chdir(Path(__file__).resolve().parent)
    manifest = json.loads(Path('strategy.json').read_bytes())
    strategy = create_strategy(values)
    with backtest_run(strategy.name()) as run, ExitStack() as stack:
        if values is not None:
            (run/"run-settings.json").write_text(json.dumps(values, ensure_ascii=False, indent=2), encoding="utf-8")
        engine = WtBtEngine(EngineType.ET_CTA, logCfg="../common/logcfgbt.yaml",
                            outDir=str(run))
        stack.callback(engine.release_backtest)
        loader = configure_backtest(engine, manifest, values, args, run, stack)
        if args.start:
            engine.configBacktest(int(args.start.strftime('%Y%m%d0930')), int(args.end.strftime('%Y%m%d1500')))
        slippage = (values or {}).get("slippage", {})
        engine.set_cta_strategy(strategy, slippage=slippage.get("value", 0),
                                isRatioSlp=slippage.get("unit") == "bps")
        engine.run_backtest()
        if loader and loader.failures:
            raise RuntimeError(f'正式回测历史加载失败 {loader.failures}')
