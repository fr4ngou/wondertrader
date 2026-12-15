from argparse import ArgumentParser
from contextlib import ExitStack
from datetime import date
from pathlib import Path
import json
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from backtest_paths import ReplayTrace, backtest_run
from market_data import configure_backtest

from wtpy import EngineType, WtBtEngine
from strategy import create_strategy


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument('--start', type=date.fromisoformat)
    parser.add_argument('--end', type=date.fromisoformat)
    parser.add_argument("--settings", type=Path)
    parser.add_argument('--market-data-config', type=Path)
    args = parser.parse_args()
    if args.market_data_config:
        args.market_data_config = args.market_data_config.resolve(strict=True)
    values = json.loads(args.settings.read_bytes()) if args.settings else None
    if bool(args.start) != bool(args.end) or args.start and args.start > args.end:
        parser.error('请同时提供有效的起止日期')
    os.chdir(Path(__file__).resolve().parent)
    manifest = json.loads(Path('strategy.json').read_bytes())
    strategy = create_strategy(values)
    with backtest_run(strategy.name()) as run, ExitStack() as stack:
        engine = WtBtEngine(EngineType.ET_CTA, logCfg="../common/logcfgbt.yaml",
                            outDir=str(run))
        stack.callback(engine.release_backtest)
        configure_backtest(engine, manifest, values, args, run)
        slippage = (values or {}).get("slippage", {})
        engine.set_cta_strategy(strategy, slippage=slippage.get("value", 0),
                                isRatioSlp=slippage.get("unit") == "bps")
        period = (values or {}).get('parameters', {}).get('period', manifest['parameters']['period']['default'])
        strategy.replay = ReplayTrace(run, period)
        engine.run_backtest()
        strategy.replay.finish()
