"""在源码工作区通过标准 wtpy CTA 引擎运行冻结的原版策略。"""
from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from guanheng_strategy_original.cli import main

    raise SystemExit(main(["run", *sys.argv[1:]]))
