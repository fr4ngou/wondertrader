from argparse import ArgumentParser
from contextlib import ExitStack
from datetime import date
import json
import os
from pathlib import Path
import shutil
import sys

from wtpy import EngineType, WtBtEngine

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1]))
from backtest_paths import ReplayTrace, backtest_run
from market_data import configure_backtest
from strategy import create_strategy


def main():
    parser = ArgumentParser(description='回测 ETF 均线或区间突破信号')
    parser.add_argument('--start', required=True, type=date.fromisoformat)
    parser.add_argument('--end', required=True, type=date.fromisoformat)
    parser.add_argument('--settings', type=Path)
    parser.add_argument('--market-data-config', type=lambda p: Path(p).resolve(strict=True))
    args = parser.parse_args()
    if args.start > args.end:
        parser.error('起始日期不得晚于结束日期')
    settings = json.loads(args.settings.read_bytes()) if args.settings else None
    manifest = json.loads((HERE/'strategy.json').read_bytes())
    strategy = create_strategy(settings)
    assets = HERE.parent/'cta'
    with backtest_run(manifest['id']) as output, ExitStack() as stack:
        shutil.copy2(HERE.parent/'common/logcfgbt.yaml', output/'logcfgbt.yaml')
        os.chdir(output)
        engine = WtBtEngine(EngineType.ET_CTA, logCfg='logcfgbt.yaml', outDir=str(output))
        stack.callback(engine.release_backtest)
        configure_backtest(engine, manifest, settings, args, output, assets=assets)
        slippage = (settings or {}).get('slippage', {})
        engine.set_cta_strategy(strategy, slippage=slippage.get('value', 0), isRatioSlp=slippage.get('unit') == 'bps')
        strategy.replay = ReplayTrace(output, strategy.period)
        engine.run_backtest()
        strategy.replay.finish()


if __name__ == '__main__':
    main()
