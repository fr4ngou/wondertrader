"""用同一个原版 CTA 进程验证 QMT Trader、Parser 和 Python 历史加载器。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[3]
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
BASE = HERE / 'fixtures/native_history'


def run_engine(sdk_library):
    import ctypes

    # 提前载入 SDK 的依赖；保留句柄到原版宿主进程退出。
    # Python 3.8+ 在 Windows 使用独立的 DLL 搜索目录，覆盖整个原生引擎生命周期。
    _dll_dir = os.add_dll_directory(str(sdk_library.parent)) if os.name == 'nt' else None
    _sdk = ctypes.CDLL(str(sdk_library))
    sys.path[:0] = [str(ROOT / 'src/QmtAdapters'), str(Path('stubs').resolve())]
    from datetime import datetime
    from history.bars import HistorySource, SHANGHAI
    from sdk.python_client import Client
    from wtpy import BaseCtaStrategy, EngineType, WtEngine
    from wtpy_native_history import legacy_loader_type, porters
    import wtpy

    print(json.dumps(porters('live', Path(wtpy.__file__).parent)), flush=True)
    engine = WtEngine(EngineType.ET_CTA, logCfg='logcfg.yaml')
    engine.init(str(BASE), 'wt.json')
    client = Client('client.json')
    start = datetime(2024, 4, 10, tzinfo=SHANGHAI)
    end = datetime(2024, 4, 11, tzinfo=SHANGHAI)
    engine.set_extended_data_loader(legacy_loader_type()(HistorySource(client), start, end, as_of=end))

    class Probe(BaseCtaStrategy):
        history_loaded = False

        def on_init(self, ctx):
            from wtpy_native_history import WT_CODE
            bars = ctx.stra_get_bars(WT_CODE, 'd1', 1, isMain=True)
            self.history_loaded = bars is not None and len(bars.ndarray) == 1 and bars.ndarray['close'][0] == 4.25

    strategy = Probe('native_cta_qmt_probe')
    engine.add_cta_strategy(strategy)
    engine.commitConfig()
    engine.run(True)
    deadline = monotonic() + 15
    while monotonic() < deadline:
        for path in Path('Logs').rglob('*.log'):
            if strategy.history_loaded and 'Trading channel ready' in path.read_text(encoding='utf-8', errors='replace'):
                print('CTA QMT trader ready', flush=True)
                # 原版在线 CTA 没有独立停机接口，隔离探针由启动它的父进程回收。
                Path('probe.ready').touch()
                Event().wait()

        sleep(.05)
    raise RuntimeError('CTA trader did not become ready')


def run_mock(library, sdk_library, parser_library):
    from plugin_rpc import (
        INSTRUMENT, STAMP, DAY, Source, accounts_pb2_grpc, common, credentials, grpc, market_pb2_grpc, orders_pb2_grpc, reports_pb2_grpc, stubs,
    )

    from qmt.proxy.v1 import history_pb2, history_pb2_grpc, reference_pb2, reference_pb2_grpc
    from wtpy_native_history import midnight_ms
    from datetime import date

    class ReadOnlySource(Source, history_pb2_grpc.HistoryServiceServicer):
        allow_commands = False

        def GetTradingDays(self, request, context):
            assert request.exchange == 'SH'
            day = 20240410
            return reference_pb2.TradingDays(days=[day] if request.first_day <= day <= request.last_day else [])

        def QueryBars(self, request, context):
            assert request.instrument == INSTRUMENT
            assert request.period == history_pb2.BAR_PERIOD_DAY
            page = history_pb2.QueryBarsResponse()
            if context is not None:
                context.set_trailing_metadata((('x-qmt-bars-wire', 'bars-protobuf-v2'),
                                               ('x-qmt-as-of-ms', str(request.as_of_ms))))
            page.bars.add(time=midnight_ms(date(2024, 4, 10)) // 1000,
                          open=4.25, high=4.25, low=4.25, close=4.25, volume=100, amount=425)
            return page

        def ListPositions(self, request, context):
            if self.host_queries.count('positions') == 0:
                self.host_queries.append('positions')
                context.abort(grpc.StatusCode.UNAVAILABLE, 'first position lookup failed')
            page = super().ListPositions(request, context)
            page.positions.add(instrument=INSTRUMENT, quantity=100, sellable_quantity=75, yesterday_quantity=80)
            return page

        def PlaceLimitOrder(self, request, context):
            self.dispatches.append('place')
            context.abort(grpc.StatusCode.PERMISSION_DENIED, 'read-only probe')

        def CancelOrder(self, request, context):
            self.dispatches.append('cancel')
            context.abort(grpc.StatusCode.PERMISSION_DENIED, 'read-only probe')

    with TemporaryDirectory() as directory, ThreadPoolExecutor(max_workers=5) as executor:
        work = Path(directory)
        plugins = work / 'traders'
        plugins.mkdir()
        shutil.copy2(library, plugins)
        (work/'parsers').mkdir()
        shutil.copy2(parser_library, work/'parsers')
        shutil.copytree(stubs.name, work/'stubs')
        configs = ROOT / 'dist/WtRunnerCta'
        for name in ('logcfg.yaml', 'actpolicy.yaml'):
            shutil.copy2(configs / name, work)
        (work / 'storage').mkdir()
        identity = str(uuid4())
        credentials(lambda name, data: (work / name).write_bytes(data), identity)
        client_id = work / 'client.id'
        client_id.write_text(identity, encoding='ascii')

        source = ReadOnlySource(identity)
        source.host_probe = True
        source.smoke_tick = common.Tick(instrument=INSTRUMENT, time_ms=STAMP, trading_day=DAY,
                                       last=4.25, volume=200, amount=850)
        server = grpc.server(executor)
        for register in (reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server,
                         accounts_pb2_grpc.add_AccountQueryServiceServicer_to_server,
                         orders_pb2_grpc.add_OrderServiceServicer_to_server,
                         reports_pb2_grpc.add_TradeReportServiceServicer_to_server,
                         market_pb2_grpc.add_MarketDataServiceServicer_to_server,
                         history_pb2_grpc.add_HistoryServiceServicer_to_server):
            register(source, server)
        tls = grpc.ssl_server_credentials([((work/'server.key').read_bytes(), (work/'server.pem').read_bytes())],
                                          (work/'ca.pem').read_bytes(), require_client_auth=True)
        port = server.add_secure_port('127.0.0.1:0', tls)
        server.start()
        try:
            files = {key: str(BASE / name) for key, name in (
                ('commodity', 'commodities.json'), ('contract', 'contracts.json'),
                ('session', 'sessions.json'), ('holiday', 'holidays.json'))}
            proxy = dict(endpoint=f'127.0.0.1:{port}', timeout_ms=3000, client_id_file=str(client_id),
                         ca_file=str(work/'ca.pem'), cert_file=str(work/'client.pem'), key_file=str(work/'client.key'))
            for key, value in {
                'commodity': {'CFFEX': {'IF': dict(
                    json.loads((BASE/'commodities.json').read_text())['SSE']['ETF'],
                    name='Mock Future', exchg='CFFEX', category=1)}},
                'contract': {'CFFEX': {'IF2601': dict(
                    code='IF2601', product='IF', exchg='CFFEX', name='Mock Future')}},
            }.items():
                basefile = json.loads(Path(files[key]).read_text())
                target = work / f'{key}.json'
                target.write_text(json.dumps(dict(basefile, **value)))
                files[key] = str(target)
            (work/'client.json').write_text(json.dumps(proxy))
            config = dict(basefiles=files, env=dict(name='cta', mode='product', product=dict(session='SD0930')),
                          bspolicy='actpolicy.yaml', data=dict(store=dict(module='WtDataStorage', path=str(work/'storage'))),
                          parsers=[dict(active=True, id='qmt', module='ParserQmtProxy', code='SSE.510300,CFFEX.IF2601', proxy=proxy)], executers=[], traders=[dict(active=True, id='readonly', module='TraderQmtProxy',
                          binding_id='offline-test', state_db=str(work/'trader-state.db'), proxy=proxy, writes_enabled=False)])
            (work/'wt.json').write_text(json.dumps(config), encoding='ascii')
            log = work / 'engine-output.log'
            command = [sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--engine',
                       '--sdk-library', str(sdk_library)]
            with log.open('wb') as output, subprocess.Popen(
                    command, cwd=work, stdout=output, stderr=subprocess.STDOUT) as child:
                try:
                    deadline = monotonic() + 25
                    while child.poll() is None and monotonic() < deadline:
                        if (work / 'probe.ready').is_file():
                            break
                        sleep(.05)
                    ready = (work / 'probe.ready').is_file() and child.poll() is None
                finally:
                    if child.poll() is None:
                        child.kill()
                    child.wait(timeout=10)
            print(log.read_text(encoding='utf-8', errors='replace'))
            if not ready:
                for path in (work/'Logs').rglob('*.log'):
                    print(path.read_text(encoding='utf-8', errors='replace'))
                raise RuntimeError('original wtpy trader probe failed before readiness')
            assert source.host_queries[:7] == ['account', 'positions', 'account', 'positions', 'orders', 'fills', 'account'], source.host_queries
            assert source.sets, 'original WT Parser did not subscribe to the ETF'
            assert not source.dispatches, source.dispatches
        finally:
            server.stop(0).wait()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--library', type=Path, help='QMT Trader library built for the current OS')
    parser.add_argument('--sdk-library', type=Path, required=True)
    parser.add_argument('--parser-library', type=Path, help='QMT Parser library built for the current OS')
    parser.add_argument('--engine', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    sdk_library = args.sdk_library.resolve(strict=True)
    if args.engine:
        run_engine(sdk_library)
    elif args.library and args.parser_library:
        run_mock(args.library.resolve(strict=True), sdk_library, args.parser_library.resolve(strict=True))
    else:
        parser.error('--library and --parser-library are required')
