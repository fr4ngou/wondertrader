"""离线安装本版观衡与 wtpy，并从独立工作目录启动选定角色。"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
INSTALL = ROOT/'installed'
SETTINGS = INSTALL/'settings-path.txt'


def install(config, uv):
    if sys.platform != 'win32' or sys.version_info[:2] != (3, 12) or struct.calcsize('P') != 8:
        raise ValueError('安装需要 Windows x64 CPython 3.12')
    if INSTALL.exists():
        raise ValueError('本目录已有安装或未完成的安装，请在新解压目录安装')
    release = json.loads((ROOT/'RELEASE.json').read_bytes())
    for role, record in release.items():
        for name, expected in record['files'].items():
            with (ROOT/role/name).open('rb') as stream:
                if hashlib.file_digest(stream, 'sha256').hexdigest() != expected:
                    raise ValueError(f'文件摘要不匹配 {role}/{name}')
    if not uv or not Path(uv).is_file():
        raise ValueError('请安装 uv，或使用 install --uv 指定 uv.exe')
    INSTALL.mkdir()
    try:
        install_components(config, uv, release)
    except BaseException:
        # 本次调用独占新建目录；失败时只回收本次安装，原有外部配置和数据保留。
        shutil.rmtree(INSTALL)
        raise


def install_components(config, uv, release):
    observer = ROOT/'observer'
    subprocess.run([sys.executable, '-I', '-B', observer/'observer-install.py', 'install',
                    '--root', observer, '--target', INSTALL/'observer', '--python', sys.executable,
                    '--uv', Path(uv).resolve(), '--manifest-sha256',
                    release['observer']['files']['OBSERVER-RUNTIME.json']], check=True)
    env = INSTALL/'wtpy'
    subprocess.run([sys.executable, '-I', '-m', 'venv', env], check=True)
    py = env/'Scripts/python.exe'
    wheels = sorted((ROOT/'wtpy/wheels').glob('*.whl'))
    subprocess.run([py, '-I', '-m', 'pip', '--isolated', 'install', '--no-index', *wheels], check=True)
    site = INSTALL/'site'
    shutil.copytree(ROOT/'wtpy/site', site)
    wrapper = site/'wtpy/wrapper/x64'
    for name in ('WtPorter.dll','WtBtPorter.dll','ReaderQmtHistory.dll','WtDataStorageLifecycle.dll'):
        shutil.copyfile(ROOT/'native'/name, wrapper/name)
    # 升级目录复用外部配置，仅在首次安装写入模板。
    config.parent.mkdir(parents=True, exist_ok=True)
    if not config.exists():
        with config.open('xb') as target:
            target.write((ROOT/'config.example.json').read_bytes())
    SETTINGS.write_text(str(config), encoding='utf-8')
    print(f'已安装，运行配置 {config}')


def start_strategy(config, action="start"):
    if action != "foreground":
        return subprocess.call([INSTALL/"wtpy/Scripts/python.exe", "-I", "-B", "-m",
                                "guanheng_wt_runtime.wtpy_service", action,
                                "--config", config.resolve(), "--installation", ROOT])
    wt = ROOT/'wtpy'
    native = ROOT/'native'
    config = config.resolve(strict=True)
    return subprocess.call([INSTALL/'wtpy/Scripts/python.exe', '-I', '-B',
                            wt/'src/QmtAdapters/wtpy_windows.py', '--site', INSTALL/'site',
                            '--porter', native/'WtPorter.dll', '--dll-dir', native/'sdk',
                            '--dll-dir', native/'deps', wt/'strategies/strategy_v1_wtpy/run_strategy.py',
                            '--config', config, '--native', native, '--demo', wt/'upstream/demos'],
                           env=dict(os.environ, PATH=os.pathsep.join(
                               [str(native/'sdk'), str(native/'deps'), os.environ['PATH']])))


def run_observer(app, cfg_path, web):
    # 与原配置同目录，保持其他相对路径的语义。
    with NamedTemporaryFile('w', encoding='utf-8', dir=cfg_path.parent, delete=False) as config:
        json.dump(web, config)
    try:
        return subprocess.call([app/'runtime/app/venv/Scripts/python.exe', '-I', '-B',
                                app/'payload/observer-web.py', 'run', '--config', config.name])
    finally:
        Path(config.name).unlink(missing_ok=True)


def start(role, seconds):
    cfg_path = Path(SETTINGS.read_text(encoding='utf-8'))
    cfg = json.loads(cfg_path.read_text(encoding='utf-8-sig'))

    def path(key):
        if not cfg.get(key):
            raise ValueError(f'请在 {cfg_path} 填写 {key}')
        return (cfg_path.parent/cfg[key]).resolve()

    archives = path('archive_root')
    archives.mkdir(parents=True, exist_ok=True)
    if role == 'observer':
        app = INSTALL/'observer'
        web = dict(cfg['web'], backtest_archive_root=str(archives), static_directory=str(app/'payload/spa'))
        if cfg.get('market_client_config'):
            web.update(qmt_market_pair_dir=str(path('pair')), qmt_market_client_config=str(path('market_client_config')))
        monitor_client = cfg.get('account_monitor_client_config')
        if not monitor_client:
            return run_observer(app, cfg_path, web)
        pair, client = path('pair'), path('account_monitor_client_config')
        # 本次启动独享快照目录；文件与凭据同处于用户指定的受控部署路径。
        with TemporaryDirectory(prefix='qmt-account-', dir=cfg_path.parent) as directory:
            output = Path(directory)/'snapshot.json'
            web.update(account_source='qmt_proxy', qmt_account_snapshot_file=str(output))
            adapter = ROOT/'wtpy/src/QmtAdapters/examples/account_monitor.py'
            command = [INSTALL/'wtpy/Scripts/python.exe', '-I', '-B', adapter,
                       '--pair', pair, '--client', client, '--output', output]
            # Observer 负责 Ctrl+C；采集子进程通过管道完成退出。
            flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == 'nt' else 0
            with subprocess.Popen(command, stdin=subprocess.PIPE, creationflags=flags) as collector:
                try:
                    return run_observer(app, cfg_path, web)
                finally:
                    # 关闭管道也覆盖 launcher 异常退出；正常退出允许当前查询结束。
                    collector.stdin.close()
                    try:
                        collector.wait(timeout=12)
                    except subprocess.TimeoutExpired:
                        collector.kill()
                        collector.wait()
    runs = path('runs')
    runs.mkdir(parents=True, exist_ok=True)
    out = runs/(role+'-'+uuid4().hex)
    wt = ROOT/'wtpy'
    adapters = wt/'src/QmtAdapters'
    native = ROOT/'native'
    if role == 'backtest':
        porter = native/'WtBtPorter.dll'
        strategy_dir = wt/'strategies/strategy_v1_wtpy'
        start_day, end_day = cfg.get('backtest_start'), cfg.get('backtest_end')
        legacy = not (start_day or end_day) and cfg.get('frozen_archive')
        if legacy:
            # 已部署的冻结回放配置继续使用其原输入和回放区间。
            args = [strategy_dir/'run_archive.py', '--archive', path('frozen_archive')]
        else:
            if not start_day or not end_day:
                raise ValueError(f'请在 {cfg_path} 填写 backtest_start 和 backtest_end（YYYY-MM-DD）')
            base = path('backtest_base_dir') if cfg.get('backtest_base_dir') else wt/'backtest/basefiles'
            args = [strategy_dir/'run_date_backtest.py', '--start', start_day, '--end', end_day,
                    '--base-dir', base, '--initial-capital-cny', str(cfg.get('initial_capital_cny', '1000000')),
                    '--fee-reserve-cny', str(cfg.get('fee_reserve_cny', '5')),
                    '--budget-fraction', str(cfg.get('budget_fraction', 0.8))]
        if legacy or cfg.get('history_loader'):
            args.extend(['--loader', path('history_loader')])
        elif cfg.get('client_config'):
            args.extend(['--client-config', path('client_config')])
        elif cfg.get('pair'):
            args.extend(['--client-config', path('pair')/'client.json'])
        else:
            raise ValueError(f'请在 {cfg_path} 配置历史加载器或当前 Proxy 的客户端连接')
        args.extend(['--history-origin', cfg.get('history_origin', 'unspecified'),
                     '--built-porter', porter, '--log', wt/'dist/WtBtRunner/logcfgbt.yaml',
                     '--archive-root', archives, '--output', out])
    else:
        porter = native/'WtPorter.dll'
        args = [adapters/'examples/wtpy_channel.py', '--build', native, '--wtpy-root', wt/'upstream',
                '--pair', path('pair'), '--output', out]
        if cfg.get('quote_code'):
            args.extend(['--quote-code', cfg['quote_code']])
        if cfg.get('client_config'):
            args.extend(['--client-config', path('client_config')])
        if seconds is not None:
            args.extend(['--observe-seconds', str(seconds)])
    env = dict(os.environ, PATH=os.pathsep.join([str(native/'sdk'), str(native/'deps'), os.environ['PATH']]))
    print(f'本次运行目录 {out}', flush=True)
    return subprocess.call([INSTALL/'wtpy/Scripts/python.exe', '-I', '-B', adapters/'wtpy_windows.py',
                            '--site', INSTALL/'site', '--porter', porter, '--dll-dir', native/'sdk',
                            '--dll-dir', native/'deps', *args], cwd=runs, env=env)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest='role', required=True)
    setup = sub.add_parser('install')
    setup.add_argument('--config', required=True, type=Path, help='各版本共用的外部运行配置')
    setup.add_argument('--uv', default=shutil.which('uv'))
    sub.add_parser('observer')
    sub.add_parser('backtest')
    strategy = sub.add_parser('strategy')
    strategy.add_argument('action', nargs='?', default='start',
                          choices=('start', 'status', 'stop', 'adopt', 'foreground'))
    strategy.add_argument('--config', required=True, type=Path)
    sub.add_parser('observe-live').add_argument('--observe-seconds', type=float)
    args = p.parse_args()
    try:
        if args.role == 'install':
            config = args.config.resolve()
            if config.is_relative_to(ROOT):
                raise ValueError('运行配置应位于版本目录之外，以便升级复用')
            install(config, args.uv)
            return 0
        if args.role == 'strategy':
            return start_strategy(args.config, args.action)
        return start(args.role, getattr(args, 'observe_seconds', None))
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        p.exit(1, str(exc)+'\n')


if __name__ == '__main__':
    raise SystemExit(main())
