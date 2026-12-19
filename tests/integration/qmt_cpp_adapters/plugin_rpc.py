"""启动隔离的 mTLS 替身，验证真实插件 DLL 的注册、回调、交易恢复与停机。"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import grpc
from google.protobuf.empty_pb2 import Empty

# 从本次检出的协议生成桩，测试证书、账户和客户端身份全部由临时目录独立持有。
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[2] / 'src/QmtAdapters')]
from proxy.generate import generate
from proxy.identity import credentials
stubs = tempfile.TemporaryDirectory()
if generate(Path(stubs.name)) != 0:
    raise RuntimeError('could not generate the test gRPC stubs')
sys.path.insert(0, stubs.name)
from qmt.proxy.v1 import accounts_pb2 as account
from qmt.proxy.v1 import accounts_pb2_grpc, common_pb2 as common
from qmt.proxy.v1 import market_pb2 as market, market_pb2_grpc, orders_pb2 as orders, orders_pb2_grpc
from qmt.proxy.v1 import reports_pb2 as reports, reports_pb2_grpc
from mock_trade_runtime import MockTradeRuntime, reference_pb2_grpc

DAY = 20260105
STAMP = int(datetime(2026, 1, 5, 2, tzinfo=timezone.utc).timestamp()) * 1000
INSTRUMENT = common.Instrument(stock_code='510300.SH')


class Source(MockTradeRuntime):
    def __init__(self, client_id):
        self.client_id = client_id
        self.changed = threading.Condition()
        self.commands = {}
        self.dispatches = []
        self.lookup = 0
        self.still_unknown_id = None
        self.still_unknown_lookups = 0
        self.emit_heartbeats = False
        self.events = []
        self.expired = None
        self.persistent_precondition_calls = 0
        self.failing_watch_subscriptions = set()
        self.failing_watch_calls = 0
        self.sets = []
        self.closed = []
        self.cursors = []
        self.smoke_tick = None
        self.smoke_mismatch = False
        self.snapshot_reads = 0
        self.host_probe = False
        self.host_queries = []
        self.reject_positions = False

    def SetSubscription(self, request, context):
        assert context.auth_context()['x509_common_name'] == [self.client_id.encode('ascii')]
        assert request.subscription.client_id == self.client_id and request.subscription.revision == 1
        if list(request.instruments) == [common.Instrument(stock_code='510500.SH')]:
            self.persistent_precondition_calls += 1
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, 'persistent upstream precondition')
        if list(request.instruments) == [common.Instrument(stock_code='510050.SH')]:
            self.failing_watch_subscriptions.add(request.subscription.subscription_id)
            return request.subscription
        assert request.instruments == [INSTRUMENT]
        if self.expired is None:
            self.expired = request.subscription.subscription_id
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, 'expired subscription')
        assert request.subscription.subscription_id != self.expired
        self.sets.append(request.subscription)
        return request.subscription

    def WatchTicks(self, request, context):
        if request.subscription.subscription_id in self.failing_watch_subscriptions:
            self.failing_watch_calls += 1
            yield market.QuoteFrame(heartbeat=common.Heartbeat(proxy_time_ms=STAMP))
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, 'persistent upstream precondition')
        assert request.subscription in self.sets
        if self.smoke_tick is not None:
            observation = common.Tick()
            observation.CopyFrom(self.smoke_tick)
            if self.smoke_mismatch:
                observation.bids.levels[0].quantity += 1
            yield market.QuoteFrame(batch=market.TickBatch(kind=market.QUOTE_BATCH_KIND_SNAPSHOT,
                ticks=[observation],cursor=b'smoke',snapshot_complete=True))
            while context.is_active():
                time.sleep(.01)
            return
        self.cursors.append(request.after_cursor)
        phase = len(self.cursors)
        expected = [b'', b'first', b'']
        assert self.cursors == expected[:phase]
        snapshot = phase != 2
        assert context.time_remaining() is None or context.time_remaining() > 3600, 'healthy stream has a unary deadline'
        tick = common.Tick(instrument=INSTRUMENT, time_ms=STAMP+phase, trading_day=DAY,
                           last=4.25, volume=199+phase, amount=(199+phase)*4.25)
        tick.bids.levels.add(price=4.12, quantity=5000)
        tick.bids.levels.add(price=4.12 if phase == 2 else 0, quantity=1200)
        ticks = [tick]
        if phase == 2:
            ticks[:0] = [common.Tick(instrument=INSTRUMENT, time_ms=STAMP, trading_day=DAY,
                                     last=price, volume=10) for price in (-1, 4.25)]
        yield market.QuoteFrame(batch=market.TickBatch(
            kind=market.QUOTE_BATCH_KIND_SNAPSHOT if snapshot else market.QUOTE_BATCH_KIND_INCREMENTAL,
            ticks=ticks,
            cursor=b'first' if phase == 1 else bytes([phase]), snapshot_complete=snapshot))
        if phase == 1:
            context.abort(grpc.StatusCode.UNAVAILABLE, 'simulated broken connection')
        if phase == 2:
            context.abort(grpc.StatusCode.OUT_OF_RANGE, 'simulated source replay gap')
        # 正常心跳持续跨过普通 RPC 的 1.5 秒期限，同一流在次日仍交付行情。
        for _ in range(8):
            yield market.QuoteFrame(heartbeat=common.Heartbeat(proxy_time_ms=STAMP))
            time.sleep(.25)
        yield market.QuoteFrame(batch=market.TickBatch(kind=market.QUOTE_BATCH_KIND_INCREMENTAL,
            ticks=[common.Tick(instrument=INSTRUMENT, time_ms=STAMP+86400000, trading_day=DAY+1,
                               last=4.25, volume=7, amount=29.75)], cursor=b'next-day'))
        while context.is_active():
            time.sleep(0.025)

    def CloseSubscription(self, request, context):
        if request.subscription_id in self.failing_watch_subscriptions:
            return Empty()
        assert request in self.sets
        self.closed.append(request)
        return Empty()

    def GetSnapshot(self, request, context):
        if self.smoke_tick is None:
            context.abort(grpc.StatusCode.UNIMPLEMENTED,'push-only test')
        assert request.instruments == [INSTRUMENT]
        self.snapshot_reads += 1
        return market.SnapshotResult(ticks=[self.smoke_tick])

    def observation(self, request):
        return self.account_info(request, DAY, STAMP)

    def GetAccount(self, request, context):
        if self.host_probe:
            self.host_queries.append('account')
        if request.binding_id != 'offline-test':
            context.abort(grpc.StatusCode.PERMISSION_DENIED, 'test account binding not granted')
        return account.AccountBalance(observation=self.observation(request), total_assets='900.00', available_cash='700')

    def ListPositions(self, request, context):
        if self.host_probe:
            self.host_queries.append('positions')
        if self.reject_positions:
            context.abort(grpc.StatusCode.UNAVAILABLE, 'position snapshot unavailable')
        page = account.PositionPage(info=account.AccountPageInfo(observation=self.observation(request)))
        if self.host_probe:
            return page
        if not request.page_token:
            page.info.next_page_token = b'position-page-2'
        else:
            assert request.page_token == b'position-page-2'
            page.positions.add(instrument=INSTRUMENT, quantity=100, sellable_quantity=75, yesterday_quantity=80)
        return page

    def ListOrders(self, request, context):
        if self.host_probe:
            self.host_queries.append('orders')
        return account.OrderPage(info=account.AccountPageInfo(observation=self.observation(request)))

    def ListFills(self, request, context):
        if self.host_probe:
            self.host_queries.append('fills')
        return account.FillPage(info=account.AccountPageInfo(observation=self.observation(request)))

    def PlaceLimitOrder(self, req, context):
        self.check_target(req.key, context)
        if req.client_tag == 'gate':
            context.abort(grpc.StatusCode.FAILED_PRECONDITION, 'write gate closed')
        if req.client_tag in ('unsent', 'unknown', 'still-unknown', 'heartbeat-unknown'):
            receipt = orders.CommandReceipt(key=req.key, phase=orders.COMMAND_PHASE_NOT_CALLED)
            if req.client_tag == 'still-unknown':
                with self.changed:
                    self.still_unknown_id = req.key.command_id
                    self.commands[req.key.command_id] = receipt
                return orders.CommandReceipt(key=req.key, phase=orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
            self.commands[req.key.command_id] = receipt
            if req.client_tag == 'heartbeat-unknown':
                with self.changed:
                    self.emit_heartbeats = True
                    self.changed.notify_all()
                return orders.CommandReceipt(key=req.key, phase=orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
            if req.client_tag == 'unknown':
                return orders.CommandReceipt(key=req.key, phase=orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
            return receipt
        assert req.limit_price == '4.25' and req.quantity == 100 and req.side == common.SIDE_BUY and req.client_tag == 'test.1'
        with self.changed:
            assert req.key.command_id not in self.commands and req.key.command_id != req.client_order_id
            self.dispatches.append('place')
            self.commands[req.key.command_id] = orders.CommandReceipt(key=req.key, phase=orders.COMMAND_PHASE_SDK_RETURNED)
            order = reports.OrderUpdate(instrument=INSTRUMENT, broker_order_id='demo-7', side=req.side,
                                        ordered_quantity=req.quantity, status=reports.ORDER_STATUS_ACCEPTED, limit_price=req.limit_price)
            fill = reports.Fill(instrument=INSTRUMENT, broker_order_id='demo-7', side=req.side,
                                price=req.limit_price, quantity=100, execution_id='demo-fill')
            shared = dict(trading_day=DAY, command_id=req.key.command_id, client_order_id=req.client_order_id)
            self.events.extend([reports.TradeEvent(cursor=b'1', order=order, **shared),
                                reports.TradeEvent(cursor=b'2', fill=fill, **shared),
                                reports.TradeEvent(cursor=b'3', fill=fill, **shared)])
            self.changed.notify_all()
        # 故意丢失已执行命令的回复；插件必须沿 GetCommand 查证，不能再次下单。
        context.abort(grpc.StatusCode.UNAVAILABLE, 'simulated reply loss')

    def GetCommand(self, req, context):
        self.check_target(req, context)
        with self.changed:
            self.lookup += 1
            if req.command_id not in self.commands:
                context.abort(grpc.StatusCode.NOT_FOUND, 'no matching command')
            if req.command_id == self.still_unknown_id:
                self.still_unknown_lookups += 1
                if self.still_unknown_lookups == 1:
                    return orders.CommandReceipt(key=self.commands[req.command_id].key,
                                                 phase=orders.COMMAND_PHASE_OUTCOME_UNKNOWN)
            return self.commands[req.command_id]

    def CancelOrder(self, req, context):
        self.check_target(req.key, context)
        with self.changed:
            assert req.original_command_id in self.commands and req.broker_order_id == 'demo-7'
            assert req.key.command_id not in self.commands
            self.dispatches.append('cancel')
            result = orders.CommandReceipt(key=req.key, phase=orders.COMMAND_PHASE_SDK_RETURNED,
                                           cancel_signal_sent=self.dispatches.count('cancel') == 2)
            self.commands[req.key.command_id] = result
            return result

    def WatchTradeReports(self, req, ctx):
        self.check_target(req, ctx)
        offset = int(req.after_cursor or b'0')
        if not offset:
            assert req.initial == reports.REPLAY_START_EARLIEST_RETAINED
        yield reports.TradeFrame(heartbeat=common.Heartbeat(proxy_time_ms=STAMP))
        while ctx.is_active():
            with self.changed:
                if len(self.events) <= offset:
                    self.changed.wait(0.05)
                available = self.events[offset:]
            if not available:
                if self.emit_heartbeats:
                    yield reports.TradeFrame(heartbeat=common.Heartbeat(proxy_time_ms=STAMP))
                continue
            for event in available:
                yield reports.TradeFrame(event=event)
                offset += 1


def run(probe, parser_smoke=None, parser_library=None, trader_host=None, trader_library=None, dll_dirs=()):
    child_env = os.environ.copy()
    if os.name == 'nt':
        # 单独构建插件时 SDK 在 sdk/，完整运行包由 --dll-dir 指定。
        sdk = probe.resolve().parent / 'sdk'
        directories = [sdk, *dll_dirs] if sdk.is_dir() else list(dll_dirs)
        for directory in directories:
            if not directory.is_dir():
                raise ValueError('native DLL directory does not exist: ' + str(directory))
        child_env['PATH'] = os.pathsep.join([*(str(d.resolve()) for d in directories), child_env['PATH']])
    with tempfile.TemporaryDirectory() as temporary:
        out = Path(temporary)
        client_id = str(uuid.uuid4())
        (out / 'client.uuid').write_text(client_id, encoding='ascii')
        credentials(lambda name, payload: (out / name).write_bytes(payload), client_id)
        server = grpc.server(ThreadPoolExecutor(max_workers=8))
        source = Source(client_id)
        for register in (reference_pb2_grpc.add_ReferenceDataServiceServicer_to_server,
                         accounts_pb2_grpc.add_AccountQueryServiceServicer_to_server,
                         market_pb2_grpc.add_MarketDataServiceServicer_to_server,
                         orders_pb2_grpc.add_OrderServiceServicer_to_server,
                         reports_pb2_grpc.add_TradeReportServiceServicer_to_server):
            register(source, server)
        pem = lambda name: (out/name).read_bytes()
        tls = grpc.ssl_server_credentials([(pem('server.key'), pem('server.pem'))], pem('ca.pem'), require_client_auth=True)
        port = server.add_secure_port('127.0.0.1:0', tls)
        server.start()
        try:
            subprocess.run([str(probe.resolve()), '127.0.0.1:'+str(port), str(out)], check=True, timeout=60, env=child_env)
            assert source.persistent_precondition_calls == 2
            assert source.failing_watch_calls == len(source.failing_watch_subscriptions) == 2
            assert source.dispatches == ['place','cancel','cancel'] and source.lookup >= 1
            assert len(source.sets) == len(source.closed) == 1
            assert source.cursors == [b'', b'first', b'']
            from trader_recovery_rpc import run_recovery
            run_recovery(probe,out,tls,child_env,DAY,STAMP,INSTRUMENT,trader_host,trader_library)
            if parser_smoke:
                config = out/'client.json'
                config.write_text(json.dumps(dict(endpoint='127.0.0.1:'+str(port),ca_file=str(out/'ca.pem'),
                    cert_file=str(out/'client.pem'), key_file=str(out/'client.key'),client_id_file=str(out/'client.uuid'),
                    timeout_ms=5000)))
                source.smoke_tick = common.Tick(instrument=INSTRUMENT,time_ms=STAMP,trading_day=DAY,
                    last=4.25,open=4.2,high=4.3,low=4.1,previous_close=4.15,volume=200,amount=850)
                source.smoke_tick.bids.levels.add(price=4.24,quantity=500)
                source.smoke_tick.asks.levels.add(price=4.26,quantity=300)
                args = [str(parser_smoke.resolve()),str(parser_library.resolve()),str(config),INSTRUMENT.stock_code]
                passed = subprocess.run(args,check=True,timeout=15,capture_output=True,text=True,env=child_env)
                evidence = json.loads(passed.stdout)
                assert evidence['result']=='PASS' and evidence['volume']==200 and evidence['last']==4.25
                source.smoke_mismatch = True
                rejected = subprocess.run(args,timeout=15,capture_output=True,text=True,env=child_env)
                assert rejected.returncode!=0 and 'no matching source snapshot' in rejected.stderr
                assert source.snapshot_reads==4 and source.sets==source.closed
                print('Parser DLL source comparison and mismatch checks passed')
            if trader_host:
                source.host_probe = True
                with source.changed:
                    source.events.clear()
                plugins = out/'traders'
                plugins.mkdir(exist_ok=True)
                for module in ('TraderQmtProxy','LegacyTraderFixture'):
                    name = module+'.dll' if os.name=='nt' else 'lib'+module+'.so'
                    shutil.copyfile(trader_library.resolve(),plugins/name)
                for module,binding,expected in (('TraderQmtProxy','offline-test','ready'),
                        ('TraderQmtProxy','unauthorized','invalid'), ('TraderQmtProxy','offline-test','rejected'),
                        ('LegacyTraderFixture','offline-test','legacy'), ('MissingModule','offline-test','invalid'),
                        ('','offline-test','invalid')):
                    source.reject_positions = binding=='offline-test' and expected=='rejected'
                    source.host_queries.clear()
                    result = subprocess.run([str(trader_host.resolve()),'127.0.0.1:'+str(port),module,binding,expected],
                                            cwd=out,timeout=15,env=child_env)
                    assert result.returncode==0, (module,binding,expected,source.host_queries)
                    if expected in ('ready','legacy'):
                        assert source.host_queries == ['account','positions','orders','fills','account']
                    elif expected=='rejected':
                        assert source.host_queries == (['account','positions'] if source.reject_positions else ['account'])
                    else:
                        assert not source.host_queries
                assert source.dispatches == ['place','cancel','cancel']
                print('Standard TraderAdapter ready, rejected login, legacy mode and missing module checks passed')
        finally:
            server.stop(0).wait()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('probe', type=Path)
    parser.add_argument('--parser-smoke',type=Path)
    parser.add_argument('--parser-library',type=Path)
    parser.add_argument('--trader-host',type=Path)
    parser.add_argument('--trader-library',type=Path)
    parser.add_argument('--dll-dir',type=Path,action='append',default=[],
                        help='additional runtime DLL directory for Windows probe processes (repeatable)')
    args = parser.parse_args()
    if bool(args.parser_smoke)!=bool(args.parser_library):
        parser.error('--parser-smoke and --parser-library must be provided together')
    if bool(args.trader_host)!=bool(args.trader_library):
        parser.error('--trader-host and --trader-library must be provided together')
    run(args.probe,args.parser_smoke,args.parser_library,args.trader_host,args.trader_library,args.dll_dir)
