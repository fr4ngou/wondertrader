"""使用临时配对和本地 mock 启动正式 run.py，验证自编译 Porter 及两只插件。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time_ns
from uuid import uuid4
from eight_etf_cta import ROOT, CODES, Market, SH, write_history, write_market_config
from plugin_rpc import (Source, accounts_pb2_grpc, credentials, grpc, market, market_pb2_grpc,
                        reports_pb2_grpc, orders_pb2_grpc, stubs)
from qmt.proxy.v1 import history_pb2 as bars, history_pb2_grpc, reference_pb2_grpc

sys.path.insert(0, str(ROOT/'integrations'))
from guanheng_market_client.runtime_status import CollectionStatusPending, read_status


class Mock(Source, Market):
    def __init__(self, identity):
        Source.__init__(self, identity)
        Market.__init__(self)
        self.host_probe = True

    def observation(self, request):
        return self.account_info(request, int(datetime.now(SH).strftime('%Y%m%d')), time_ns()//1000000)

    def SetSubscription(self, request, context):
        assert context.auth_context()['x509_common_name'] == [self.client_id.encode()]
        self.sets.append({i.stock_code for i in request.instruments})
        return request.subscription

    def WatchTicks(self, request, context):
        while context.is_active():
            yield market.QuoteFrame(heartbeat={})
            sleep(.3)

    def QueryBars(self, request, context):
        if request.period == bars.BAR_PERIOD_DAY:
            return Market.QueryBars(self, request, context)
        page = bars.BarPage()
        page.info.source_version = 'mock-minutes'
        return page

    def PlaceLimitOrder(self, request, context):
        self.dispatches.append('place')
        context.abort(grpc.StatusCode.PERMISSION_DENIED, 'read only')

    def CancelOrder(self, request, context):
        self.dispatches.append('cancel')
        context.abort(grpc.StatusCode.PERMISSION_DENIED, 'read only')


def stage_online_market(work, instruments, config_version):
    import wtpy
    from wtpy.wrapper import WtDataHelper
    from wtpy_native_history import porters

    today = datetime.now(SH).date()
    first = today - timedelta(days=365)
    hashes = {purpose: porters(mode, Path(wtpy.__file__).parent)['sha256']
              for purpose, mode in (('online', 'live'), ('backtest', 'backtest'))}
    shared, storage = write_market_config(work, first, today, instruments, hashes, config_version=config_version)
    (storage/'work/market').mkdir(parents=True)
    write_history(WtDataHelper(), wtpy.WTSBarStruct, Market(), storage, instruments, first, today)
    return shared


def stage_launch(work, deployment, identity):
    # Launch 要求部署与策略同目录。只复制代码和公共样本，不接触本机在线部署与账户状态。
    folder = work/'strategies/strategy_v1_wtpy'
    original = ROOT/'strategies/strategy_v1_wtpy'
    folder.mkdir(parents=True)
    for pattern in ('*.py', '*/**/*.py', 'strategy.json', 'basefiles/*.json'):
        for source in original.glob(pattern):
            target = folder/source.relative_to(original)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
    for name in ('strategies/online_runtime.py', 'strategies/attribution.py', 'strategies/runtime_paths.py', 'strategies/market_data.py',
                 'strategies/wtpy_demos/cta/actpolicy.yaml', 'dist/WtRunnerCta/logcfg.yaml'):
        (work/name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT/name, work/name)
    sys.path.insert(0, str(ROOT/'strategies'))
    from online_runtime import FIELDS, digest, recovery_id
    from history.factors import PROOF
    from native_runtime import library
    entry, manifest = folder/'run.py', folder/'strategy.json'
    config = folder/'online.local.json'
    config.write_text(json.dumps(deployment))
    spec = json.loads(manifest.read_bytes())
    values = dict(strategy=spec['id'], entry=entry.name, instruments=spec['instruments'],
                  benchmarks=spec['benchmarks'], parameters={k: v['default'] for k, v in spec['parameters'].items()})
    run = uuid4().hex
    common = dict(run_id=run, strategy_version='mock', config_version=1, parameters_digest=digest(values))
    shared = stage_online_market(work, spec['instruments'], common['config_version'])
    proof = work/'market-data/factors'/PROOF
    reader_digest = sha256((Path(deployment['parser_library']).parent / library('WtDataStorage')).read_bytes()).hexdigest()
    proof.write_text(json.dumps(dict(json.loads(proof.read_bytes()), reader=reader_digest)))
    expected = dict(**identity, **common, strategy_id=spec['id'], enable_execution=deployment['enable_execution'],
                    identity_digest=digest([1, *(identity[key] for key in FIELDS)]),
                    client_config=deployment['client'], market_data_config=str(shared),
                    deployment_digest=sha256(config.read_bytes()).hexdigest(),
                    manifest_digest=sha256(manifest.read_bytes()).hexdigest(),
                    entry_digest=sha256(entry.read_bytes()).hexdigest())
    proxy = json.loads(Path(deployment['client']).read_bytes())
    key = recovery_id(expected['identity_digest'], {k: work/proxy[k] for k in ('ca_file', 'client_id_file')})
    expected.update(runtime_dir=str(work/'strategy-runtime'/spec['id']/key), process_generation=Mock.generation)
    descriptor = work/run/'expected.json'
    descriptor.parent.mkdir()
    descriptor.write_text(json.dumps(expected))
    settings = work/'settings.json'
    settings.write_text(json.dumps(dict(**values, **common, runs_root=str(work), descriptor_ref=run+'/expected.json',
                                      descriptor_digest=sha256(descriptor.read_bytes()).hexdigest())))
    return entry, settings, descriptor.parent/'status.json'


def main(args):
    with TemporaryDirectory() as temp, ThreadPoolExecutor(12) as pool:
        work = Path(temp).resolve()
        ident = str(uuid4())
        credentials(lambda name, data: (work/name).write_bytes(data), ident)
        (work/'client.id').write_text(ident)
        mock = Mock(ident)
        mock.allow_commands = args.mock_executor
        server = grpc.server(pool)
        for register in (accounts_pb2_grpc.add_AccountQueryServiceServicer_to_server,
                         market_pb2_grpc.add_MarketDataServiceServicer_to_server,
                         orders_pb2_grpc.add_OrderServiceServicer_to_server,
                         reports_pb2_grpc.add_TradeReportServiceServicer_to_server,
                         history_pb2_grpc.add_HistoryServiceServicer_to_server,
                         reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server):
            register(mock, server)
        tls = grpc.ssl_server_credentials([((work/'server.key').read_bytes(), (work/'server.pem').read_bytes())],
              (work/'ca.pem').read_bytes(), require_client_auth=True)
        port = server.add_secure_port('127.0.0.1:0', tls)
        server.start()
        try:
            (work/'client.json').write_text(json.dumps(dict(endpoint=f'127.0.0.1:{port}',timeout_ms=5000,
                ca_file='ca.pem',key_file='client.key',cert_file='client.pem',client_id_file='client.id')))
            deployment = dict(client=str(work/'client.json'), binding_id='offline-test', source_id='offline',
                sdk_library=str(args.sdk_library.resolve()), parser_library=str(args.parser_library.resolve()),
                trader_library=str(args.trader_library.resolve()), stubs=stubs.name,
                enable_execution=args.mock_executor)
            if args.dependency_dir:
                deployment['dependency_dir'] = str(args.dependency_dir.resolve())
            entry, settings, status = stage_launch(work, deployment, mock.identity)
            log = work/'child.log'
            paths = os.pathsep.join(map(str, (ROOT/'src/QmtAdapters', ROOT/'apps/guanheng')))
            with log.open('wb') as out, subprocess.Popen([sys.executable, '-B', str(entry),
                    '--settings',str(settings)],cwd=work, stdout=out, stderr=subprocess.STDOUT,
                    env=dict(os.environ,PYTHONIOENCODING='utf8', PYTHONPATH=paths)) as proc:
                try:
                    deadline = monotonic()+45
                    logs = [log]
                    while proc.poll() is None and monotonic()<deadline:
                        logs = list(work.rglob('*.log'))
                        # 启动预热日线，主周期缺少分钟线时仍可由八只原码 Tick 推进。
                        try:
                            state = read_status(status)
                        except (FileNotFoundError, CollectionStatusPending):
                            state = {}
                        if (state.get('initialization')=='ready' and state.get('runtime_state')=='running'
                                and state.get('trade_channel') == 'ready'
                                and any('Trading channel ready' in f.read_text(errors='replace') for f in logs)
                                and any('Adjusting factors of 8 contracts loaded via extended loader' in
                                        f.read_text(errors='replace') for f in logs)
                                and mock.sets and set.union(*mock.sets)==CODES
                                and (not args.mock_executor or any('exec' in str(f.parent).lower() for f in logs))):
                            break
                        sleep(.1)
                    else:
                        raise RuntimeError(str([(str(f.relative_to(work)), f.read_text(errors='replace')[-1400:]) for f in logs]) + ' mock events ' +
                            repr((mock.sets, mock.queries, mock.host_queries)))
                    assert not mock.dispatches and mock.queries == {(s, bars.ADJUSTMENT_RAW) for s in CODES}
                    config_path, = work.rglob('wt.json')
                    native = json.loads(config_path.read_bytes())
                    assert Path(native['basefiles']['session']) == ROOT/'dist/common/sessions.json'
                    assert native['env']['product']['rollover'] and native['traders'][0]['keep_market_on_day_change']
                    if args.mock_executor:
                        mock.generation = 'new-proxy'
                        assert proc.wait(timeout=15) != 0
                        final = json.loads(status.read_bytes())
                        assert final['runtime_state'] == 'failed' and final['trade_channel'] == 'identity_changed'
                    else:
                        operation = uuid4().hex
                        status.with_name('stop-request.json').write_text(json.dumps(dict(
                            run_id=state['run_id'], operation_id=operation)))
                        assert proc.wait(timeout=15) == 0
                        final = json.loads(status.read_bytes())
                        assert final['stop_ready'] and final['stop_operation_id'] == operation
                    assert not mock.dispatches
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
        finally:
            server.stop(0).wait()
        print('PASS 八 ETF run.py：受管运行、原版 CTA、真实 Parser/Trader、八证券订阅与模拟账户就绪')

if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('sdk-library','parser-library','trader-library'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--mock-executor', action='store_true', help='仅对本用例临时 mock 加载执行器')
    parser.add_argument('--dependency-dir',type=Path)
    main(parser.parse_args())
