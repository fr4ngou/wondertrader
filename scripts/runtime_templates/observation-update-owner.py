"""在当前进程启动市场观察 Worker，供服务管理器使用。"""

import argparse
from pathlib import Path

from guanheng_app.observation.worker import main as run_worker


def main(argv=None):
    """沿统一 Worker 入口前台运行，停止信号直接交给 Worker。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True, help='观察任务 JSON 配置')
    args = parser.parse_args(argv)
    return run_worker(['--config', str(args.config), '--daemon'])


if __name__ == '__main__':
    raise SystemExit(main())
