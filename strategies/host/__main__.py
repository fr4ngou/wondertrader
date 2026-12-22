"""统一 CLI 入口：`python -m strategies.host run ...` 与 `python -m strategies.host backtest ...`。"""
from __future__ import annotations

from argparse import ArgumentParser
from datetime import date
import json
from pathlib import Path
import sys

from .runner import BacktestRunner, OnlineRunner

_BT_DEPLOYMENT_HELP = '未指定 --market-data-config 时，从部署配置定位本地行情与日历。回测不连接 QMT'


def build_parser() -> ArgumentParser:
    parser = ArgumentParser(prog='python -m strategies.host', description='WonderTrader 原生 wtpy 策略通用宿主')
    sub = parser.add_subparsers(dest='command', required=True)

    run_p = sub.add_parser('run', help='在线独立启动单策略或已保存策略组')
    run_p.add_argument('strategy', nargs='?', help='策略编号（与 --group 互斥）')
    run_p.add_argument('--group', dest='group_id', help='已保存在 groups.json 中的稳定策略组编号（与位置参数 strategy 互斥）')
    run_p.add_argument('--params', help='参数覆盖 JSON 文件路径或内联 JSON 对象')
    run_p.add_argument('--settings', type=Path, help='观衡 / WatchDog 传入的完整运行快照 JSON 文件')
    run_p.add_argument('--deployment', type=Path, help='指定 online.local.json 部署配置文件路径')
    run_p.add_argument('--state-root', type=Path, help='指定共享运行状态根目录 state_root')
    run_p.add_argument('--strategy-root', type=Path, help='指定策略扫描根目录 strategy_root')
    run_p.add_argument('--run-id', help='指定 32 位十六进制运行编号（用于观衡异步错误回显）')
    run_p.add_argument('--launch-source', default='cli', choices=('cli', 'watchdog', 'scheduler'))

    bt_p = sub.add_parser('backtest', help='独立执行同一策略类的历史回测')
    bt_p.add_argument('strategy', help='策略编号')
    bt_p.add_argument('--start', type=date.fromisoformat, help='回测开始日期 YYYY-MM-DD（缺省取清单默认值）')
    bt_p.add_argument('--end', type=date.fromisoformat, help='回测结束日期 YYYY-MM-DD（缺省取清单默认值）')
    bt_p.add_argument('--params', help='参数覆盖 JSON 文件路径或内联 JSON 对象')
    bt_p.add_argument('--settings', type=Path, help='观衡回测任务传入的 settings.json 路径')
    bt_p.add_argument('--deployment', type=Path, help=_BT_DEPLOYMENT_HELP)
    bt_p.add_argument('--strategy-root', type=Path, help='指定策略扫描根目录 strategy_root')
    bt_p.add_argument('--market-data-config', type=Path, help='行情存储与日历配置文件路径')
    bt_p.add_argument('--slippage', type=int, help='CTA 模拟滑点数值')
    bt_p.add_argument('--slippage-unit', default='ticks', choices=('ticks', 'bps'), help='滑点单位')
    bt_p.add_argument('--no-trace', action='store_true', help='关闭 ReplayTrace 采样（用于零副作用对照验证）')

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == 'run':
        params = args.params
        strategy_id = args.strategy
        group_id = args.group_id
        run_id = args.run_id
        state_root = args.state_root
        strategy_root = args.strategy_root
        launch_source = args.launch_source

        launch_target = None
        if args.settings is not None:
            snap = json.loads(args.settings.resolve(strict=True).read_bytes())
            run_id = run_id or snap.get('run_id')
            if snap.get('runs_root') and state_root is None:
                state_root = Path(snap['runs_root']).resolve().parent
            if snap.get('strategy_root') and strategy_root is None:
                strategy_root = Path(snap['strategy_root']).resolve()
            launch_source = snap.get('launch_source', 'watchdog')
            if isinstance(snap.get('launch_target'), dict):
                launch_target = snap['launch_target']
            if not strategy_id and not group_id:
                if snap.get('strategy'):
                    strategy_id = snap['strategy']
                    params = snap
                elif snap.get('portfolio_id'):
                    group_id = snap['portfolio_id']
            elif strategy_id and params is None:
                params = snap

        if bool(strategy_id) == bool(group_id):
            parser.error('请提供 <strategy> 或 --group <group_id> 二者之一（不可同时提供）')

        runner = OnlineRunner(strategy_root=strategy_root)
        runner.run(
            strategy_id=strategy_id,
            group_id=group_id,
            params=params,
            launch_target=launch_target,
            deployment_path=args.deployment,
            state_root=state_root,
            run_id=run_id,
            launch_source=launch_source,
        )
        return 0

    if args.command == 'backtest':
        params = args.params
        slippage = dict(value=args.slippage, unit=args.slippage_unit) if args.slippage is not None else None
        if args.settings is not None:
            snap = json.loads(args.settings.resolve(strict=True).read_bytes())
            params = snap
            if slippage is None and 'slippage' in snap:
                slippage = snap['slippage']
        runner = BacktestRunner(strategy_root=args.strategy_root)
        runner.run(
            args.strategy,
            start=args.start,
            end=args.end,
            params=params,
            deployment_path=args.deployment,
            market_data_config=args.market_data_config,
            slippage=slippage,
            record_trace=not args.no_trace,
        )
        return 0

    return 1


def _locate_repo_and_strategy_root(strategy_folder: Path) -> tuple[Path, Path]:
    folder = Path(strategy_folder).resolve()
    for candidate in (folder.parent, *folder.parents):
        if (candidate / 'host' / '__init__.py').is_file():
            return candidate.parent, candidate
        if (candidate / 'strategies' / 'host' / '__init__.py').is_file():
            return candidate, candidate / 'strategies'
    # 兼容被复制到临时工作目录执行的单策略脚本：按当前 host 模块反推主源码仓，保留当前策略目录上层为 strategy_root
    repo_root = Path(__file__).resolve().parents[2]
    for candidate in (folder.parent, *folder.parents):
        if (candidate / 'backtest_paths.py').is_file():
            return repo_root, candidate
    return repo_root, folder.parent


def forward_script_online(strategy_folder: str | Path, argv: list[str] | None = None) -> int:
    """供策略目录内 3 行 run.py 薄转发器调用，兼容 --settings / --params / --deployment。"""
    folder = Path(strategy_folder).resolve()
    manifest_data = json.loads((folder / 'strategy.json').read_bytes())
    strategy_id = manifest_data['id']
    repo_root, strategy_root = _locate_repo_and_strategy_root(folder)

    parser = ArgumentParser(description=f'{strategy_id} 在线运行入口（转发至 strategies.host）')
    parser.add_argument('--settings', type=Path)
    parser.add_argument('--params')
    parser.add_argument('--deployment', type=Path)
    parser.add_argument('--state-root', type=Path)
    parser.add_argument('--run-id')
    parser.add_argument('--launch-source', default='cli', choices=('cli', 'watchdog', 'scheduler'))
    args = parser.parse_args(argv)

    params = args.params
    run_id = args.run_id
    state_root = args.state_root
    launch_source = args.launch_source
    if args.settings is not None:
        snap = json.loads(args.settings.resolve(strict=True).read_bytes())
        params = snap
        run_id = run_id or snap.get('run_id')
        if snap.get('runs_root') and state_root is None:
            state_root = Path(snap['runs_root']).resolve().parent
        launch_source = snap.get('launch_source', 'watchdog')

    runner = OnlineRunner(repo_root=repo_root, strategy_root=strategy_root)
    runner.run(
        strategy_id=strategy_id,
        params=params,
        deployment_path=args.deployment,
        state_root=state_root,
        run_id=run_id,
        launch_source=launch_source,
    )
    return 0


def forward_script_backtest(strategy_folder: str | Path, argv: list[str] | None = None) -> dict:
    """供策略目录内 3 行 runBT.py 薄转发器调用，兼容 --start / --end / --settings / --params / --market-data-config。"""
    folder = Path(strategy_folder).resolve()
    manifest_data = json.loads((folder / 'strategy.json').read_bytes())
    strategy_id = manifest_data['id']
    repo_root, strategy_root = _locate_repo_and_strategy_root(folder)

    parser = ArgumentParser(description=f'{strategy_id} 回测入口（转发至 strategies.host）')
    parser.add_argument('--start', type=date.fromisoformat)
    parser.add_argument('--end', type=date.fromisoformat)
    parser.add_argument('--settings', type=Path)
    parser.add_argument('--params')
    parser.add_argument('--deployment', type=Path, help=_BT_DEPLOYMENT_HELP)
    parser.add_argument('--market-data-config', type=Path, help='行情存储与日历配置文件路径')
    parser.add_argument('--capital', type=float)
    parser.add_argument('--fee-reserve', type=float)
    parser.add_argument('--budget-fraction', type=float)
    args = parser.parse_args(argv)
    if bool(args.start) != bool(args.end) or (args.start and args.end and args.start > args.end):
        parser.error('请同时提供有效的起止日期')

    params = args.params
    slippage = None
    if args.settings is not None:
        snap = json.loads(args.settings.resolve(strict=True).read_bytes())
        params = snap
        if 'slippage' in snap:
            slippage = snap['slippage']
    cli_overrides = {
        k: v
        for k, v in (
            ('capital', args.capital),
            ('fee_reserve', args.fee_reserve),
            ('budget_fraction', args.budget_fraction),
        )
        if v is not None
    }
    if cli_overrides:
        if isinstance(params, dict):
            merged = dict(params)
            merged_p = dict(merged.get('parameters') or {})
            merged_p.update(cli_overrides)
            merged['parameters'] = merged_p
            params = merged
        else:
            params = cli_overrides

    runner = BacktestRunner(repo_root=repo_root, strategy_root=strategy_root)
    return runner.run(
        strategy_id,
        start=args.start,
        end=args.end,
        params=params,
        deployment_path=args.deployment,
        market_data_config=args.market_data_config.resolve(strict=True) if args.market_data_config else None,
        slippage=slippage,
    )


if __name__ == '__main__':
    sys.exit(main())
