"""源码工作区的显式入口；安装后使用 resonance-original。"""

from pathlib import Path
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from guanheng_strategy_original.cli import main

    raise SystemExit(main())
