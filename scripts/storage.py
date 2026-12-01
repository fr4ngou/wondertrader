"""统一存储位置的操作员入口；原WT/观衡控制器继续拥有全部启停和恢复。"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def _module(name, path):
    specification = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(specification)
    sys.modules[name] = module
    specification.loader.exec_module(module)
    return module


# 从独立工具的固定源码读取这一模块，避免替换已采用环境的旧market-client发行。
StorageLayout = _module('_guanheng_storage_layout', ROOT / 'integrations/guanheng_market_client/storage_layout.py').StorageLayout
runtime = _module('_guanheng_storage_runtime', ROOT / 'scripts/storage_runtime.py')


def _parser():
    parser = argparse.ArgumentParser(description='按职责配置存储位置；正式根切换须沿原采用协议', allow_abbrev=False)
    parser.add_argument('--storage-config', type=Path)
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('inspect')
    path = commands.add_parser('path')
    path.add_argument('--area', choices=('development', 'tests', 'build', 'research', 'evidence', 'cache'), required=True)
    path.add_argument('--task', required=True)
    path.add_argument('--topic')
    path.add_argument('--create', action='store_true')
    for name in ('check', 'run'):
        command = commands.add_parser(name)
        command.add_argument('--target', choices=('wt', 'web', 'observation'), required=True)
        command.add_argument('--group-config', type=Path)
        if name == 'run':
            command.add_argument('--action', choices=('start', 'stop', 'status'), required=True)
            command.add_argument('--entrypoint', type=Path,
                                 help='仅stop/status可显式使用原DEPLOYMENT，存储配置损坏时仍能正常关闭')
    backtest = commands.add_parser('backtest')
    backtest.add_argument('--python', required=True, type=Path)
    backtest.add_argument('--formal', action='store_true')
    backtest.add_argument('--topic')
    backtest.add_argument('--experiment')
    backtest.add_argument('arguments', nargs=argparse.REMAINDER)
    research = commands.add_parser('research')
    research.add_argument('--python', required=True, type=Path)
    research.add_argument('--script', required=True, type=Path)
    research.add_argument('--topic', required=True)
    research.add_argument('--experiment', required=True)
    research.add_argument('--output-option', choices=('--output', '--root'), default='--output')
    research.add_argument('arguments', nargs=argparse.REMAINDER)
    return parser


def _entry(layout, target):
    if target == 'wt':
        return runtime.read_json(layout.path('runtime.wt_service') / 'DEPLOYMENT.json')
    filename = 'DEPLOYMENT.json' if target == 'web' else 'UPDATE-DEPLOYMENT.json'
    return runtime.read_json(layout.path('runtime.observer_entry') / filename)


def _original(entry, target, action, group):
    if target == 'wt':
        return Path(entry['operator_entry']), [action, '--group-config', str(group or entry['group_configuration'])]
    if target == 'web':
        return Path(entry['tool']), [action, '--profile', entry['source_profile']]
    return Path(entry['controller']), [action, '--profile', 'live']


def _check(layout, target, entry, group):
    if target == 'wt':
        return runtime.verify_group(layout, group or entry['group_configuration'])
    if group is not None:
        raise ValueError('storage_group_only_for_wt')
    if target == 'web':
        runtime.verify_observer(layout)
    else:
        runtime.verify_observation(layout)
    return {'paths_match': True, 'target': target}


def _run_entry(path, arguments):
    # 同一解释器、同一原入口及参数；不新增业务owner或改原关闭顺序。
    sys.argv = [str(path), *arguments]
    runpy.run_path(str(path), run_name='__main__')
    return 0


def _call(arguments, **kwargs):
    if os.name == 'nt' and Path(sys.executable).stem.casefold() == 'pythonw':
        kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
    return subprocess.call(arguments, **kwargs)


def main(argv=None):
    arguments = sys.argv[1:] if argv is None else argv
    args = _parser().parse_args(arguments)
    try:
        original_only = args.command == 'run' and args.entrypoint is not None
        if original_only:
            if args.action == 'start':
                raise ValueError('storage_start_requires_configuration')
            entry = runtime.read_json(args.entrypoint)
            layout = None
        else:
            checking = args.command != 'run' or args.action == 'start'
            layout = StorageLayout.load(args.storage_config, check_existing=checking)
        if args.command == 'inspect':
            print(json.dumps(layout.snapshot(), ensure_ascii=True))
            return 0
        if args.command == 'path':
            print(layout.work_directory(args.area, args.task, topic=args.topic, create=args.create))
            return 0
        if args.command == 'research':
            tail = args.arguments[1:] if args.arguments[:1] == ['--'] else args.arguments
            if any(arg in ('--output', '--root') or arg.startswith(('--output=', '--root=')) for arg in tail):
                raise ValueError('storage_research_output_override')
            work = layout.work_directory('research', args.experiment, topic=args.topic)
            environment = dict(os.environ, GUANHENG_STORAGE_CONFIG=str(layout.source))
            return _call([str(args.python), '-B', str(args.script), args.output_option, str(work), *tail],
                                   env=environment)
        if args.command == 'backtest':
            tail = args.arguments[1:] if args.arguments[:1] == ['--'] else args.arguments
            if any(arg == '--work-root' or arg.startswith('--work-root=') for arg in tail):
                raise ValueError('storage_backtest_work_root_override')
            archive = any(arg == '--archive-label' or arg.startswith('--archive-label=') for arg in tail)
            if args.formal != archive:
                raise ValueError('storage_formal_report_requires_explicit_archive')
            if args.formal:
                if args.topic is not None or args.experiment is not None:
                    raise ValueError('storage_formal_report_has_no_research_identity')
                work = layout.path('formal_reports_root')
            else:
                work = layout.work_directory('research', args.experiment, topic=args.topic, create=True)
            environment = dict(os.environ, GUANHENG_STORAGE_CONFIG=str(layout.source))
            return _call([str(args.python), '-I', '-B', '-m', 'guanheng_wt_runtime.backtest_cli',
                                    '--work-root', str(work), *tail], env=environment)
        if not original_only:
            entry = _entry(layout, args.target)
        python = Path(entry['python']).resolve()
        if not args.worker:
            return _call([str(python), '-I', '-B', str(Path(__file__).resolve()), '--worker', *arguments])
        if Path(sys.executable).resolve() != python:
            raise ValueError('storage_wrong_owner_interpreter')
        if args.command == 'check' or args.action == 'start':
            result = _check(layout, args.target, entry, args.group_config)
            if args.command == 'check':
                print(json.dumps({'schema': 'guanheng.storage-check.v1', 'passed': True,
                                  'configuration_sha256': layout.sha256, **result}, ensure_ascii=True))
                return 0
        if layout is not None:
            os.environ['GUANHENG_STORAGE_CONFIG'] = str(layout.source)
            if args.target == 'web':
                # 原profile内的同值仍由原Web工具按SHA加载；这里先核并注入同一路径。
                os.environ.update(layout.observer_environment(os.environ))
        path, tail = _original(entry, args.target, args.action, args.group_config)
        return _run_entry(path, tail)
    except (OSError, ValueError, KeyError, TypeError, ImportError) as error:
        # 仅输出固定错误种类，原私有配置及连接字段不进入控制台。
        print(json.dumps({'schema': 'guanheng.storage-result.v1', 'passed': False,
                          'error_type': type(error).__name__,
                          'error_code': str(error) if isinstance(error, ValueError)
                          and str(error).startswith('storage_') else 'storage_operation_failed'}, ensure_ascii=True))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
