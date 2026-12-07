from pathlib import Path
import os
import signal
import time

from wtpy import EngineType, WtEngine
from strategy import create_strategy


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    engine = WtEngine(EngineType.ET_HFT, logCfg="../common/logcfg.yaml")
    engine.init("../common", "config.yaml")
    engine.commitConfig()
    engine.add_hft_strategy(create_strategy(), trader="demo")
    # 原版 Porter 以独立进程运行。Ctrl+C 交给操作系统终止整个示例。
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    engine.run(True)
    while True:
        time.sleep(1)
