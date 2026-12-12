"""Windows QMT 采集验收。只使用独立的只读配对和工程 build 下的目录。"""
import argparse
from contextlib import closing
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace


ROOT = Path(__file__).resolve().parents[3]
BUILD = ROOT / 'build'
ADAPTER = ROOT / 'src/QmtAdapters'
SAMPLE_SYMBOLS = ('510300.SH', '159780.SZ')
sys.path[:0] = [str(ADAPTER), *(str(ROOT / 'connectors/qmt_shm' / area) for area in ('agent', 'host'))]


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=('plugins', 'prepare', 'install', 'status', 'history', 'storage'))
    cli.add_argument('--manager', type=Path, default=BUILD/'qmt-proxy-manager/QmtProxyManager-win-x64')
    cli.add_argument('--qmt', type=Path, default=Path('C:/gjzqqmt'))
    cli.add_argument('--model', default='wtcollection')
    cli.add_argument('--helper', type=Path, default=ROOT.parent/'wtpy/wtpy/wrapper/x64/WtDtHelper.dll')
    cli.add_argument('--port', type=int, default=18445, help='独立验收 Proxy 端口，真实链路各步骤须使用同一端口（默认 18445）')
    cli.add_argument('--day', help='已收盘交易日 YYYYMMDD')
    args = cli.parse_args()
    if not 1 <= args.port <= 65535:
        cli.error('--port 必须介于 1 和 65535 之间')
    if os.name != 'nt':
        cli.error('Windows only')
    if args.action == 'storage':
        from proxy.generate import generate

        validation = BUILD/'collection-validation'
        validation.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix='sdk-', dir=validation) as directory:
            if generate(Path(directory)):
                cli.error('无法生成 mock 验收使用的协议模块')
            sys.path.insert(0, directory)
            verify_native_storage(args.helper.resolve(strict=True), SAMPLE_SYMBOLS)
        return
    manager = args.manager.resolve(strict=True)
    if not manager.is_relative_to(BUILD.resolve()):
        cli.error('管理器必须位于当前工程 build 下')

    from manager import collection
    from manager.install import _existing, digest, install_agent, model_path
    from manager.runtime import ProxyRuntime, _load, _save
    from manager.setup import BASE_PROFILE, new_pair
    from proxy.collection_profile import collection_profile

    adaptations = BUILD/'qmt-adapters'
    if args.action == 'plugins':
        temporary = BUILD/'collection-validation/temp'
        temporary.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, TMP=str(temporary), TEMP=str(temporary))
        subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('plugin_rpc.py')),
                        str(adaptations/'QmtPluginProbe.exe'), '--parser-smoke', str(adaptations/'QmtParserSmoke.exe'),
                        '--parser-library', str(adaptations/'runtime/ParserQmtProxy.dll'),
                        '--dll-dir', str(adaptations/'runtime')], env=env, check=True)
        return

    validation_root = BUILD/'collection-validation'/f'proxy-{args.port}'
    defaults = collection.defaults(manager, validation_root)
    sample = defaults['storage_root']
    settings_file = sample/'collection.json'
    if args.action == 'prepare' and not settings_file.exists():
        defaults.update(model=args.model, adapters=adaptations/'runtime', data_helper=args.helper.resolve(strict=True),
                        contracts=sample/'contracts.json')
        model_path(args.qmt, args.model)
        source = _load(ROOT/'strategies/strategy_v1_wtpy/basefiles/contracts.json')
        contracts = {'SSE': {'510300': source['SSE']['510300']}, 'SZSE': {'159780': source['SZSE']['159780']}}
        sample.mkdir(parents=True, exist_ok=True)
        _save(defaults['contracts'], contracts)
        if not defaults['pair'].exists():
            profile = collection_profile(_load(BASE_PROFILE), collection.stock_scope(contracts))
            new_pair(defaults['pair'], args.qmt/'bin.x64/pythonw.exe', ADAPTER/'distribution/CPYTHON-3.6.8-LICENSE.txt',
                     BASE_PROFILE, '127.0.0.1', 'localhost', args.port, approved_profile=json.dumps(profile).encode())
        _save(settings_file, {key: str(value) for key, value in defaults.items()})

    cfg = collection.settings(settings_file)
    if any(not cfg[key].is_relative_to(BUILD.resolve()) for key in ('pair', 'work', 'archive')):
        cli.error('验收配对、工作区与归档都须位于当前工程 build 下')
    sys.path.insert(0, str(cfg['pair']/'sdk'))
    runtime = ProxyRuntime(cfg['pair'])
    if args.action == 'prepare':
        from manager.runtime import _lease
        cfg['work'].mkdir(parents=True, exist_ok=True)
        with _lease(cfg['work']/'collection.lock') as acquired:
            if not acquired:
                raise RuntimeError('采集正在运行')
            print('QuoteFactory work directory:', collection.prepare(cfg))
        info = runtime.start()
        print('Read-only capture proxy:', info['state'], info['endpoint'])
    elif args.action == 'install':
        if cfg['model'].casefold() != args.model.casefold():
            raise ValueError('指定的测试模型名与采集配置不同')
        target = model_path(args.qmt, cfg['model'])
        existing = digest(_existing(target))
        if existing is None:
            raise ValueError('请先在 QMT 创建、编译并关闭同名的只读测试模型')
        install_agent(cfg['pair'], args.qmt, cfg['model'], existing)
        assert digest(target.read_bytes()) == digest((cfg['pair']/'strategy.py').read_bytes())
        print('Installed and verified capture model:', target.name)
    elif args.action == 'status':
        info = runtime.status()
        print('capture:', info['state'], info['components'].get('qmt_agent_link'), info['endpoint'])
    else:
        if not args.day:
            cli.error('history 需要 --day')
        from history.bars import HistorySource, SHANGHAI, expected_recent, from_day
        from sdk.python_client import Client
        from proxy.collection_archive import Dsb, PERIODS, publish_day

        day = int(args.day)
        start = datetime.combine(from_day(day), time.min, SHANGHAI)
        end = start + timedelta(days=1)
        with closing(Client(cfg['pair']/'client.json')) as sdk:
            history = HistorySource(sdk)
            for symbol in sorted(cfg['symbols']):
                prefix = 'SSE' if symbol.endswith('.SH') else 'SZSE'
                for period in ('m1', 'm5', 'd1'):
                    result = history.query(f'{prefix}.{symbol[:6]}', period, start, end, as_of=end)
                    expected = set(expected_recent([day], period, start, end, PERIODS[period][2]))
                    actual = {bar.start for bar in result.bars}
                    missing = [stamp.strftime('%H:%M') for stamp in sorted(expected - actual)]
                    extra = [stamp.strftime('%H:%M') for stamp in sorted(actual - expected)]
                    print(symbol, period, len(result.bars), 'complete', result.complete,
                          'missing', missing[:4], 'extra', extra[:4], flush=True)
            # 验证历史补查到原生 DSB，保留正式区和真实 Writer 标记。
            scratch = validation_root/args.day
            staging = scratch/'input'
            staging.mkdir(parents=True, exist_ok=True)
            (staging/'marker.ini').write_text(f'[markers]\nSD0930={day}\n', encoding='ascii')
            result = publish_day(Dsb(cfg['data_helper']), history, staging, scratch/'native-dsb', day, cfg['symbols'])
            print('Windows DSB round trip:', result['state'], 'pending', len(result['failures']))
            return int(result['state'] != 'published')


def verify_native_storage(data_helper, symbols):
    from history.bars import Bar, HistoryResult, expected_recent
    from proxy.collection_archive import Dsb, PERIODS, publish_day

    day = 20261209

    def mock_history(_code, period, start, end, *, as_of):
        count = PERIODS[period][2]
        stamps = expected_recent([day], period, start, min(end, as_of), count)
        return HistoryResult(tuple(Bar(stamp, 2, 2, 2, 2, 100, 200) for stamp in stamps),
                             'mock', True, 'mock-v1')

    parent = BUILD/'collection-validation'
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='storage-mock-', dir=parent) as workspace:
        staging = Path(workspace)/'input'
        staging.mkdir()
        (staging/'marker.ini').write_text(f'[markers]\nSD0930={day}\n', encoding='ascii')
        result = publish_day(Dsb(data_helper), SimpleNamespace(query=mock_history), staging,
                             Path(workspace)/'native-dsb', day, symbols)
        expected = len(PERIODS) * len(symbols)
        if result['state'] != 'published' or len(result['finished']) != expected:
            raise RuntimeError(f'原生 DSB mock 验收失败：{result["failures"]}')
        print('Windows mock DSB round trip passed:', expected, 'symbol/period combinations')


if __name__ == '__main__':
    sys.exit(main())
