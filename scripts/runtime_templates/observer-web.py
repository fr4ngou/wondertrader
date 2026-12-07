"""从一份 JSON 前台运行观衡 Web，由外部服务管理器负责启停。"""

import argparse
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import json
import os
from pathlib import Path


# 文件配置中的相对路径统一以配置所在目录解释。
PATH_SETTINGS = (
    'observation_root', 'wt_current_file', 'wt_status_file', 'wt_instance_catalog',
    'backtest_archive_root', 'watchlist_root', 'live_strategy_history_root',
    'security_catalog_file', 'static_directory', 'log_file', 'qmt_account_snapshot_file',
    'qmt_market_pair_dir', 'qmt_market_client_config',
)


def read_config(path):
    """读取明文配置，保留现有 GUANHENG_* 环境设置作为缺省值。"""
    from guanheng_app.settings import ConsoleSettings

    path = path.resolve()
    values = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(values, dict):
        raise ValueError('Web 配置须为 JSON 对象')

    for key in PATH_SETTINGS:
        value = values.get(key)
        if value:
            values[key] = str((path.parent / value).resolve())

    host = values.get('host', os.environ.get('GUANHENG_WEB_HOST', '127.0.0.1'))
    port = int(values.get('port', os.environ.get('GUANHENG_WEB_PORT', '18143')))
    if host not in ('127.0.0.1', '::1') or not 1 <= port <= 65535:
        raise ValueError('Web 监听须使用回环地址与 1 至 65535 的端口')

    settings = ConsoleSettings.from_environment({
        key: value for key, value in values.items() if key in ConsoleSettings.model_fields
    })
    static = values.get('static_directory', os.environ.get('GUANHENG_STATIC_DIRECTORY'))
    log_file = values.get('log_file', os.environ.get('GUANHENG_WEB_LOG_FILE'))
    return settings, host, port, static, log_file


def run(config):
    """在当前进程启动 Uvicorn，沿应用生命周期关闭读取资源。"""
    import uvicorn
    from guanheng_app.__main__ import HTTP_LOOP
    from guanheng_app.app import create_app

    settings, host, port, static, log_file = read_config(config)
    with ExitStack() as stack:
        if log_file:
            log = stack.enter_context(Path(log_file).open('a', encoding='utf-8', buffering=1))
            stack.enter_context(redirect_stdout(log))
            stack.enter_context(redirect_stderr(log))
        app = create_app(settings=settings, static_directory=static)
        uvicorn.run(app, host=host, port=port, access_log=False, loop=HTTP_LOOP)
    return 0 if getattr(app.state, 'shutdown_complete', False) else 2


def main(argv=None):
    """前台命令接收显式配置，Ctrl+C 由 Uvicorn 处理。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('run',))
    parser.add_argument('--config', type=Path, required=True, help='Web JSON 配置')
    args = parser.parse_args(argv)
    try:
        return run(args.config)
    except (OSError, ValueError, TypeError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    raise SystemExit(main())
