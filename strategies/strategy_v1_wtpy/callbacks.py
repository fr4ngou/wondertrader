"""普通 CTA 示例也可在独立的 wtpy 环境中从源码启动。"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "strategy_native"))
try:
    from guanheng_strategy_native.wtpy_callbacks import CheckedStrategy
finally:
    sys.path.pop(0)
