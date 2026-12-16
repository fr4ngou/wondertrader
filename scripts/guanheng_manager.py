"""运行工程中的观衡服务管理器。"""

import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'apps/guanheng_manager'))
sys.path.insert(1, str(ROOT / 'apps/guanheng'))

from guanheng_manager.__main__ import main  # noqa: E402


if __name__ == '__main__':
    raise SystemExit(main())
