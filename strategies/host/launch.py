"""独立宿主启动入口：无需外部预置 PYTHONPATH，可在任意工作目录直接被 WatchDog / Web 回测拉起。"""
from pathlib import Path
import sys

_REPO_ROOT = str(Path(__file__).resolve().parents[2])
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from strategies.host.__main__ import main  # noqa: E402

if __name__ == '__main__':
    sys.exit(main())
