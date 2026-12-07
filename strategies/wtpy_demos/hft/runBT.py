from pathlib import Path
import os

from wtpy import EngineType, WtBtEngine
from strategy import create_strategy


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    engine = WtBtEngine(EngineType.ET_HFT, logCfg="../common/logcfgbt.yaml")
    engine.init("../common", "configbt.yaml")
    engine.set_hft_strategy(create_strategy())
    try:
        engine.run_backtest()
    finally:
        engine.release_backtest()
