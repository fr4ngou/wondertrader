"""脚本入口沿用同仓的通用 wtpy CTA 归档发布器。"""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
try:
    from wtpy_backtest_archive import publish_result
finally:
    sys.path.pop(0)

__all__ = ["publish_result"]
