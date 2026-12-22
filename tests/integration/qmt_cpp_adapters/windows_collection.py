"""Windows QMT 采集验收。独立配对保存在 build，也可用现有全推凭据测速。"""
import argparse
from contextlib import closing
from datetime import datetime, time, timedelta
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter


ROOT = Path(__file__).resolve().parents[3]
BUILD = ROOT / 'build'
ADAPTER = ROOT / 'src/QmtAdapters'
SAMPLE_SYMBOLS = ('510300.SH', '159780.SZ')
sys.path[:0] = [str(ADAPTER), *(str(ROOT / 'connectors/qmt_shm' / area) for area in ('agent', 'host'))]


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('action', choices=('plugins', 'prepare', 'install', 'status', 'history', 'benchmark', 'stop', 'storage'))
    cli.add_argument('--manager', type=Path, default=BUILD/'qmt-proxy-manager/QmtProxyManager-win-x64')
    cli.add_argument('--qmt', type=Path, default=Path('C:/gjzqqmt'))
    cli.add_argument('--model', default='wtcollection')
    cli.add_argument('--helper', type=Path, default=BUILD/'wt-native/runtime/WtDtHelper.dll')
    cli.add_argument('--port', type=int, default=18445, help='独立验收 Proxy 端口，真实链路各步骤须使用同一端口（默认 18445）')
    cli.add_argument('--day', help='已收盘交易日 YYYYMMDD')
    cli.add_argument('--symbols', nargs='+', default=SAMPLE_SYMBOLS, help='benchmark 使用的沪深证券代码')
    cli.add_argument('--client-config', type=Path, help='benchmark 使用现有只读全推通道的 client.json')
    args = cli.parse_args()
    if not 1 <= args.port <= 65535:
        cli.error('--port 必须介于 1 和 65535 之间')
    if os.name != 'nt' and args.action != 'storage':
        cli.error('Windows only')
    if args.action in ('history', 'benchmark') and not args.day:
        cli.error(f'{args.action} 需要 --day')
    if args.client_config is not None and args.action != 'benchmark':
        cli.error('--client-config 仅用于 benchmark')
    if args.action == 'benchmark':
        from proxy.collection_profile import STOCK_OR_ETF

        symbols = args.symbols
        if (not 2 <= len(symbols) <= 16 or len(set(symbols)) != len(symbols)
                or any(not STOCK_OR_ETF.fullmatch(symbol) for symbol in symbols)):
            cli.error('benchmark 需要 2 至 16 个不重复的沪深股票或 ETF 代码')
        if args.client_config is not None:
            from proxy.generate import generate

            validation = BUILD/'collection-validation'
            validation.mkdir(parents=True, exist_ok=True)
            with TemporaryDirectory(prefix='sdk-', dir=validation) as directory:
                if generate(Path(directory)):
                    cli.error('无法生成 QMT 协议模块')
                run_benchmark(args, args.client_config, directory)
            return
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

    from manager.install import _existing, digest, install_agent, model_path
    from manager.runtime import ProxyRuntime, _load, _save
    from manager.setup import BASE_PROFILE, new_pair
    from proxy.collection_profile import collection_profile

    adaptations = BUILD/'wt-native'
    if args.action == 'plugins':
        temporary = BUILD/'collection-validation/temp'
        temporary.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, TMP=str(temporary), TEMP=str(temporary))
        subprocess.run([sys.executable, '-B', str(Path(__file__).with_name('plugin_rpc.py')),
                        str(adaptations/'runtime/tests/QmtPluginProbe.exe'), '--parser-smoke', str(adaptations/'runtime/tests/QmtParserSmoke.exe'),
                        '--parser-library', str(adaptations/'runtime/ParserQmtProxy.dll'),
                        '--dll-dir', str(adaptations/'runtime')], env=env, check=True)
        return

    validation_root = BUILD/'collection-validation'/f'proxy-{args.port}'
    sample = validation_root/'collection'
    pair = (sample/'pair').resolve()
    if not pair.is_relative_to(BUILD.resolve()):
        cli.error('验收配对须位于当前工程 build 下')
    metadata = sample/'gateway.json'
    if args.action == 'prepare' and not metadata.exists():
        model_path(args.qmt, args.model)
        sample.mkdir(parents=True, exist_ok=True)
        if pair.exists():
            cli.error('当前验收端口已用于另一套配对，请更换端口')
        profile = collection_profile(_load(BASE_PROFILE))
        new_pair(pair, args.qmt/'bin.x64/pythonw.exe', ADAPTER/'distribution/CPYTHON-3.6.8-LICENSE.txt',
                 BASE_PROFILE, '127.0.0.1', 'localhost', args.port, approved_profile=json.dumps(profile).encode())
        _save(metadata, {'model': args.model})

    cfg = _load(metadata)
    if not cfg:
        cli.error('请先使用 prepare 准备只读全推验收配对')
    runtime = ProxyRuntime(pair)
    if args.action == 'prepare':
        info = runtime.start()
        print('Read-only capture proxy:', info['state'], info['endpoint'])
    elif args.action == 'install':
        if cfg['model'].casefold() != args.model.casefold():
            raise ValueError('指定的测试模型名与采集配置不同')
        target = model_path(args.qmt, cfg['model'])
        existing = digest(_existing(target))
        if existing is None:
            raise ValueError('请先在 QMT 创建、编译并关闭同名的只读测试模型')
        install_agent(pair, args.qmt, cfg['model'], existing)
        assert digest(target.read_bytes()) == digest((pair/'strategy.py').read_bytes())
        print('Installed and verified capture model:', target.name)
    elif args.action == 'status':
        info = runtime.status()
        print('capture:', info['state'], info['components'].get('qmt_agent_link'), info['endpoint'])
    elif args.action == 'stop':
        info = runtime.status()
        if info['pid'] is not None:
            runtime.stop_and_wait(info['generation'])
        print('Stopped read-only capture proxy:', info['endpoint'])
    elif args.action == 'benchmark':
        run_benchmark(args, pair/'client.json', pair/'sdk')
    elif args.action == 'history':
        sys.path.insert(0, str(pair/'sdk'))
        from history.bars import HistorySource, SHANGHAI, expected_recent, from_day
        from sdk.python_client import Client
        from proxy.collection_archive import Dsb, PERIODS, publish_day

        day = int(args.day)
        start = datetime.combine(from_day(day), time.min, SHANGHAI)
        end = start + timedelta(days=1)
        with closing(Client(pair/'client.json')) as sdk:
            history = HistorySource(sdk)
            for symbol in sorted(SAMPLE_SYMBOLS):
                prefix = 'SSE' if symbol.endswith('.SH') else 'SZSE'
                for period in ('m1', 'm5', 'd1'):
                    result = history.query(f'{prefix}.{symbol[:6]}', period, start, end, as_of=end)
                    expected = set(expected_recent([day], period, start, end))
                    actual = {bar.time for bar in result.bars}
                    missing = [stamp.strftime('%H:%M') for stamp in sorted(expected - actual)]
                    extra = [stamp.strftime('%H:%M') for stamp in sorted(actual - expected)]
                    print(symbol, period, len(result.bars), 'complete', result.complete,
                          'missing', missing[:4], 'extra', extra[:4], flush=True)
            # 验证历史补查到原生 DSB，保留正式区和真实 Writer 标记。
            scratch = validation_root/args.day
            staging = scratch/'input'
            staging.mkdir(parents=True, exist_ok=True)
            (staging/'marker.ini').write_text(f'[markers]\nSD0930={day}\n', encoding='ascii')
            result = publish_day(Dsb(args.helper.resolve(strict=True)), history, staging, scratch/'native-dsb', day, SAMPLE_SYMBOLS, reconcile=True)
            print('Windows DSB round trip:', result['state'], 'pending', len(result['failures']))
            return int(result['state'] != 'published')


def run_benchmark(args, client_config, stubs):
    sys.path.insert(0, str(stubs))
    from history.bars import HistorySource
    from sdk.python_client import Client

    with closing(Client(client_config)) as sdk:
        benchmark_history(HistorySource(sdk), args.symbols, int(args.day))


def benchmark_history(history, symbols, day):
    from history.bars import SHANGHAI, from_day
    from proxy.collection_archive import PERIODS

    start = datetime.combine(from_day(day), time.min, SHANGHAI)
    end = start + timedelta(days=1)
    # 单标的查询以 as_of 裁剪右界，给它足够余量以保留同一个完整交易日窗口。
    cutoff = end + timedelta(days=1)
    codes = tuple(f'{"SSE" if symbol.endswith(".SH") else "SZSE"}.{symbol[:6]}' for symbol in symbols)
    for period in PERIODS:
        def batch():
            result = history.query_closed_batch(codes, period, day)
            if result is None:
                raise RuntimeError('验收 Proxy 和 QMT Agent 必须同时更新到支持 QueryBarsBatch 的版本')
            return result

        def singles():
            return {code: history.query(code, period, start, end, as_of=cutoff, adjustment='none') for code in codes}

        def verify(batched, individual):
            for code in codes:
                part = batched[code]
                if not part.bars:
                    raise RuntimeError(f'{code} {day} {period} 没有可用于测速的缓存 K 线')
                if part.bars != individual[code].bars:
                    raise RuntimeError(f'{code} {day} {period} 批量与逐个查询的 K 线不一致')

        # 预热连接和缓存，每轮交换查询顺序，校验放在计时之外。
        individual = singles()
        verify(batch(), individual)
        counts = {symbol: len(individual[code].bars) for symbol, code in zip(symbols, codes)}
        elapsed = {'batch': [], 'singles': []}
        methods = {'batch': batch, 'singles': singles}
        for index in range(4):
            order = tuple(methods) if index % 2 == 0 else tuple(reversed(methods))
            results = {}
            for name in order:
                started = perf_counter()
                results[name] = methods[name]()
                elapsed[name].append((perf_counter() - started) * 1000)
            verify(results['batch'], results['singles'])
        batch_ms = median(elapsed['batch'])
        singles_ms = median(elapsed['singles'])
        print(json.dumps(dict(day=day, period=period, adjustment='none', symbols=symbols,
                              bars_per_symbol=counts, batch_ms=round(batch_ms, 2),
                              singles_ms=round(singles_ms, 2), speedup=round(singles_ms / batch_ms, 2))), flush=True)


def verify_native_storage(data_helper, symbols):
    from history.bars import Bar, HistoryResult, expected_recent
    from proxy.collection_archive import Dsb, PERIODS, publish_day

    day = 20261209

    class MockHistory:
        def query_batch(self, codes, period, start, end, *, as_of):
            stamps = expected_recent([day], period, start, min(end, as_of))
            rows = tuple(Bar(stamp, 2, 2, 2, 2, 100, 200) for stamp in stamps)
            return {code: HistoryResult(rows, 'mock', True) for code in codes}

    parent = BUILD/'collection-validation'
    parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='storage-mock-', dir=parent) as workspace:
        staging = Path(workspace)/'input'
        staging.mkdir()
        published = Path(workspace) / 'history'
        published.mkdir()
        (published / 'marker.ini').write_text(f'[markers]\nSD0930={day}\n', encoding='ascii')
        result = publish_day(Dsb(data_helper), MockHistory(), staging, published, day, symbols,
                             reconcile=True, marker_root=published)
        expected = len(PERIODS) * len(symbols)
        if result['state'] != 'published' or len(result['finished']) != expected:
            raise RuntimeError(f'原生 DSB mock 验收失败：{result["failures"]}')
        print('Native mock DSB round trip passed:', expected, 'symbol/period combinations')


if __name__ == '__main__':
    sys.exit(main())
