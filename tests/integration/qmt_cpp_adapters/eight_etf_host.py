"""使用临时配对和本地 mock 启动正式 run.py，验证原版 Porter 及两只插件。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic, sleep, time_ns
from uuid import uuid4
from eight_etf_cta import ROOT, CODES, Market, SH
from plugin_rpc import (Source, account, accounts_pb2_grpc, credentials, grpc, market, market_pb2_grpc,
                        reports_pb2_grpc, orders_pb2_grpc, stubs)
from qmt.proxy.v1 import history_pb2 as bars, history_pb2_grpc, reference_pb2_grpc


class Mock(Source, Market):
    def __init__(self, identity):
        Source.__init__(self, identity)
        Market.__init__(self)
        self.host_probe = True

    @staticmethod
    def observation(request):
        return account.AccountObservation(binding_id='offline-test', source_id='offline',
            trading_day=int(datetime.now(SH).strftime('%Y%m%d')), observed_at_ms=time_ns()//1000000)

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
        page.info.scanned.CopyFrom(request.query.range)
        return page

    def PlaceLimitOrder(self, request, context):
        self.dispatches.append('place')
        context.abort(grpc.StatusCode.PERMISSION_DENIED, 'read only')

    def CancelOrder(self, request, context):
        self.dispatches.append('cancel')
        context.abort(grpc.StatusCode.PERMISSION_DENIED, 'read only')


def main(args):
    with TemporaryDirectory() as temp, ThreadPoolExecutor(12) as pool:
        work = Path(temp)
        ident = str(uuid4())
        credentials(lambda name, data: (work/name).write_bytes(data), ident)
        (work/'client.id').write_text(ident)
        mock = Mock(ident)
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
            deployment = dict(client='client.json', binding_id='offline-test', source_id='offline',
                sdk_library=str(args.sdk_library.resolve()), parser_library=str(args.parser_library.resolve()),
                trader_library=str(args.trader_library.resolve()), stubs=stubs.name,
                holidays=str(Path(__file__).resolve().parent/'fixtures/native_history/holidays.json'),
                enable_execution=args.mock_executor)
            if args.dependency_dir:
                deployment['dependency_dir'] = str(args.dependency_dir.resolve())
            config = work/'online.local.json'
            config.write_text(json.dumps(deployment))
            log = work/'child.log'
            with log.open('wb') as out, subprocess.Popen([sys.executable, '-B', str(ROOT/'strategies/strategy_v1_wtpy/run.py'),
                    '--deployment',str(config)],cwd=work, stdout=out, stderr=subprocess.STDOUT,
                    env=dict(os.environ,PYTHONIOENCODING='utf8')) as proc:
                try:
                    deadline = monotonic()+45
                    while proc.poll() is None and monotonic()<deadline:
                        logs = list(work.rglob('*.log'))
                        if (any('Trading channel ready' in f.read_text(errors='replace') for f in logs)
                                and mock.sets and set.union(*mock.sets)==CODES and len(mock.queries)==16
                                and (not args.mock_executor or any('exec' in str(f.parent).lower() for f in logs))):
                            break
                        sleep(.1)
                    else:
                        raise RuntimeError(str([(str(f.relative_to(work)), f.read_text(errors='replace')[-1400:]) for f in logs]) + ' mock events ' +
                            repr((mock.sets, mock.queries, mock.host_queries)))
                    assert not mock.dispatches
                finally:
                    proc.kill()
                    proc.wait()
        finally:
            server.stop(0).wait()
        print('PASS 八 ETF run.py：原版 CTA、真实 Parser/Trader、八证券订阅、日线加载与模拟账户就绪')

if __name__=='__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('sdk-library','parser-library','trader-library'):
        parser.add_argument('--'+name, type=Path, required=True)
    parser.add_argument('--mock-executor', action='store_true', help='仅对本用例临时 mock 加载执行器')
    parser.add_argument('--dependency-dir',type=Path)
    main(parser.parse_args())
