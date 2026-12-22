"""用本地 mTLS 客户端逐个验证公开 RPC、请求字段和模拟盘中生命周期。"""
from datetime import datetime, timedelta
import importlib
import json
import shutil
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from uuid import uuid4

import grpc

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
ADAPTER = ROOT / 'src/QmtAdapters'
sys.path[:0] = [str(HERE), str(ADAPTER), str(ROOT / 'connectors/qmt_shm/agent'), str(ROOT / 'connectors/qmt_shm/host')]
from mock_terminal import AgentChannel, BINDING, CODE, DAY, Frame, MIDNIGHT, OPEN
from proxy.generate import generate
from proxy import trade_mode
from proxy.identity import activate, credentials, initialize, issue

STUBS = tempfile.TemporaryDirectory()
if generate(Path(STUBS.name)):
    raise RuntimeError('gRPC stub generation failed')
sys.path.insert(0, STUBS.name)
from google.protobuf.message_factory import GetMessageClass
from local_proxy import serve
from proxy.market import DEFAULTS
from qmt.proxy.v1 import accounts_pb2 as accounts, common_pb2 as common, history_pb2 as hist
from qmt.proxy.v1 import market_pb2 as market, orders_pb2 as orders, reference_pb2 as ref, reports_pb2 as reports
from sdk.python_client import Client
from history.bars import BAR_METADATA, HistorySource, SHANGHAI, expected_recent, milliseconds

SYMBOL = common.Instrument(stock_code=CODE)
INVALID = grpc.StatusCode.INVALID_ARGUMENT
DENIED = grpc.StatusCode.PERMISSION_DENIED
STALE = grpc.StatusCode.OUT_OF_RANGE
FAILED = grpc.StatusCode.FAILED_PRECONDITION


def uid():
    return str(uuid4())


def leaves(message):
    for field in message.fields:
        if field.message_type:
            for child in leaves(field.message_type):
                yield field.name+'.'+child
        else:
            yield field.name


TARGET = dict(source_id='offline', binding_id=BINDING, active_trade_route='qmt_counter', route_epoch=1)


def order_request(side=common.SIDE_BUY):
    return orders.PlaceLimitOrderRequest(key=orders.CommandKey(expected=TARGET, binding_id=BINDING, command_id=uid()),
        client_order_id=uid(), client_tag='test', instrument=SYMBOL, side=side, quantity=100,
        limit_price='2.100', expires_at_ms=int(time.time()*1000)+60000)


def history_query(start=MIDNIGHT, end=MIDNIGHT+2*86400000):
    return hist.HistoryQuery(instrument=SYMBOL, range=dict(start_ms=start, end_ms=end))


class AgentTimer(unittest.TestCase):
    def test_legacy_and_configured_timer_intervals(self):
        from unittest.mock import Mock
        base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
        for value in (None, 20, 0, True, 2.5):
            with self.subTest(value=value):
                profile = dict(base) if value is None else dict(base, agent_tick_ms=value)
                fixture = AgentChannel(profile, ADAPTER)
                self.addCleanup(fixture.worker.shutdown)
                fixture.terminal.run_time = Mock()
                if value is not None and (type(value) is not int or value <= 0):
                    with self.assertRaisesRegex(ValueError, 'agent_tick_ms'):
                        fixture.namespace['init'](fixture.terminal)
                    fixture.terminal.run_time.assert_not_called()
                else:
                    fixture.namespace['init'](fixture.terminal)
                    callback, interval, _ = fixture.terminal.run_time.call_args.args
                    self.assertEqual((callback, interval), ('agent_tick', f'{value or 100}nMilliSecond'))
                    fixture.namespace['stop'](fixture.terminal)


class SourceSend(unittest.TestCase):
    def test_reply_credit_counts_published_bytes_and_preserves_blocked_reply(self):
        from types import SimpleNamespace
        from guanheng_qmt_shm_agent.builtin_shm import BuiltinMemoryFramer, PendingIO
        from guanheng_qmt_shm_agent.protocol import ProtocolError, canonical
        from guanheng_qmt_shm_agent.source_connection import SourceConnection, TickCredit

        sent = []
        blocked = True

        def publish(packet, deadline):
            if blocked:
                raise PendingIO()
            sent.append((packet, deadline))

        framer = SimpleNamespace(_check=lambda: None, _try_send_packet=publish)
        framer.try_send = lambda value, deadline: BuiltinMemoryFramer.try_send(framer, value, deadline)
        session = SimpleNamespace(framer=framer, outgoing=lambda packet: {'payload': packet}, _sent=0)
        link = SourceConnection.__new__(SourceConnection)
        link._check = lambda: None
        link.session = session
        link.pending = None
        link.budget = SimpleNamespace(io_seconds=2)
        credit = TickCredit(4096)
        packet = {'result': [1, 2]}

        with self.assertRaises(PendingIO):
            link.send(packet, credit)
        deadline = link.send_deadline
        self.assertEqual((sent, session._sent, credit.frames, credit.bytes), ([], 0, 4, 0))
        with self.assertRaisesRegex(ProtocolError, 'pending original source frame differs'):
            link.send({'result': [1, 3]}, credit)

        blocked = False
        link.send(packet, credit)
        encoded = canonical({'payload': packet})
        self.assertEqual(sent, [(encoded, deadline)])
        self.assertEqual((session._sent, credit.frames, credit.bytes), (1, 3, len(encoded)))
        self.assertIsNone(link.pending)

        link.send(packet, credit)
        self.assertEqual((session._sent, credit.frames, credit.bytes), (2, 2, 2 * len(encoded)))


class MockQmt(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        base = json.loads((ADAPTER/'proxy/readonly.example.json').read_bytes())
        extra = json.loads((ADAPTER/'proxy/account-reports.readonly.example.json').read_bytes())
        extra['trade_binding'].update(account_id='simulated', account_environment='simulation',
                                      binding_id=BINDING, strategy_name=BINDING)
        extra['account_binding'].update(account_id='simulated', account_environment='simulation')
        profile = dict(base, **extra)
        profile.update(writes_enabled=True,
                       operations=base['operations']+extra['operations']+['PlaceLimitOrder','CancelOrder'])
        self.channel = AgentChannel(profile, ADAPTER)
        self.term = self.channel.terminal
        ident = uid()
        fp = credentials(lambda name, data:(self.work/name).write_bytes(data), ident)
        principal = dict(client_id=ident, bindings=[BINDING], writes_enabled=True)
        cfg = dict(DEFAULTS, channel={'profile':profile}, clients={fp:principal}, endpoint='127.0.0.1:0', source_id='offline',
                   workers=5, page_size=8, max_page_tokens=128, page_ttl_seconds=60, rpc_timeout_seconds=3,
                   heartbeat_seconds=.04, quote_poll_seconds=.01)
        proxy = serve(self.work, cfg, self.channel)
        self.port = port = proxy.__enter__()
        self.addCleanup(proxy.__exit__, None, None, None)
        registrations = []
        for file in sorted((ROOT/'proto/qmt/proxy/v1').glob('*.proto')):
            module = 'qmt.proxy.v1.'+file.stem+'_pb2'
            for svc in importlib.import_module(module).DESCRIPTOR.services_by_name.values():
                rpc = importlib.import_module(module+'_grpc')
                registrations.append((svc, getattr(rpc, svc.name+'Stub')))
        (self.work/'client.id').write_text(ident)
        config = dict(endpoint='127.0.0.1:'+str(port), timeout_ms=3000,
                      client_id_file=str(self.work/'client.id'), ca_file=str(self.work/'ca.pem'),
                      key_file=str(self.work/'client.key'), cert_file=str(self.work/'client.pem'))
        path = self.work/'client.json'
        path.write_text(json.dumps(config))
        self.sdk = Client(path)
        self.addCleanup(self.sdk.close)
        self.descriptors, self.rpcs = {}, {}
        for svc, stub_type in registrations:
            stub = stub_type(self.sdk.channel)
            for method in svc.methods:
                self.assertNotIn(method.name,self.rpcs)
                self.descriptors[method.name] = method
                self.rpcs[method.name] = getattr(stub,method.name)
        # 有效回报心跳证明采集线程已取得这次模拟 Agent 的尾部，再运行写入场景。
        deadline = time.monotonic()+3
        while True:
            stream = self.sdk.reports.WatchTradeReports(reports.WatchTradeReportsRequest(expected=TARGET, binding_id=BINDING, initial=1), timeout=3)
            try:
                self.assertTrue(next(stream).HasField('heartbeat'))
                break
            except grpc.RpcError as error:
                if error.code() != grpc.StatusCode.UNAVAILABLE or time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
            finally:
                stream.cancel()

    def call(self, name, req):
        return self.rpcs[name](req, timeout=3, metadata=BAR_METADATA if name.startswith('QueryBars') else ())

    def readonly_client(self):
        if not hasattr(self,'readonly'):
            directory = self.work/'readonly'
            issued = directory/'issued.pem'
            issue(self.work,initialize(directory),issued)
            self.readonly = Client(activate(directory,issued,self.work/'ca.pem','127.0.0.1',self.port))
            self.addCleanup(self.readonly.close)
        return self.readonly

    def assert_rpc_error(self, name, req, expected, rpc=None):
        with self.assertRaises(grpc.RpcError) as caught:
            result = (rpc or self.rpcs[name])(req, timeout=3, metadata=BAR_METADATA if name.startswith('QueryBars') else ())
            if self.descriptors[name].server_streaming:
                try:
                    next(result)
                finally:
                    result.cancel()
        self.assertEqual(caught.exception.code(), expected)

    def test_runtime_info_and_legacy_write(self):
        info = self.sdk.reference.GetRuntimeInfo(ref.RuntimeInfoRequest(), timeout=2)
        self.assertEqual(info.api_version, 2)
        self.assertEqual(info.account.active_trade_route, 'qmt_counter')
        req = order_request()
        req.key.ClearField('expected')
        with self.assertRaises(grpc.RpcError) as denied:
            self.sdk.orders.PlaceLimitOrder(req, timeout=2)
        self.assertEqual(denied.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)

    def test_history_and_reference(self):
        periods = {hist.BAR_PERIOD_MINUTE: ('1m',60000), hist.BAR_PERIOD_MINUTE_5: ('5m',300000),
                   hist.BAR_PERIOD_DAY: ('1d',86400000)}
        adjustments = {hist.ADJUSTMENT_RAW:'none', hist.ADJUSTMENT_FORWARD:'front', hist.ADJUSTMENT_BACKWARD:'back',
                       hist.ADJUSTMENT_FORWARD_RATIO:'front_ratio', hist.ADJUSTMENT_BACKWARD_RATIO:'back_ratio'}
        self.assertEqual(set(hist.BarPeriod.values()), {0,*periods})
        self.assertEqual(set(hist.Adjustment.values()), {0,*adjustments})
        for period,(source_period,size) in periods.items():
            for adj,source_adj in adjustments.items():
                with self.subTest(period=source_period, adjustment=source_adj):
                    start = MIDNIGHT if period == hist.BAR_PERIOD_DAY else OPEN + size
                    req = hist.QueryBarsRequest(period=period, adjustment=adj, instrument=SYMBOL, range=history_query(start,start+2*size).range)
                    page = self.call('QueryBars', req)
                    self.assertEqual((page.bars[0].time,page.bars[0].volume), (start // 1000,100))
                    self.assertEqual(self.term.reads[-1], (CODE, source_period, source_adj))
                    self.assertEqual(len(page.bars), 2)
                    self.assertEqual(page.bars[1].time, (start + size) // 1000)
        q = history_query()
        q.page_size = 1
        for name, field in [('QueryTicks','ticks'),('QueryAdjustmentFactors','factors')]:
            with self.subTest(rpc=name):
                first = self.call(name, hist.QueryTicksRequest(query=q) if field=='ticks' else q)
                self.assertTrue(first.info.next_page_token)
                q.page_token = first.info.next_page_token
                second = self.call(name, hist.QueryTicksRequest(query=q) if field=='ticks' else q)
                q.ClearField('page_token')
                if field == 'ticks':
                    self.assertEqual([x.ticks[0].time_ms for x in (first,second)], [OPEN,OPEN+1])
                else:
                    self.assertEqual([x.factors[0].source_factor for x in (first,second)], [1.5,2])
                self.assertFalse(second.info.next_page_token)
        for code in (CODE, '000001.SZ'):
            self.assertEqual(self.call('GetInstrument',common.Instrument(stock_code=code)).instrument.stock_code,code)
            query = ref.TradingDaysRequest(exchange=code[-2:], first_day=DAY,last_day=DAY+1)
            self.assertEqual(list(self.call('GetTradingDays',query).days), [DAY,DAY+1])
        self.term.missing = True
        self.term.downloads.clear()
        req = hist.QueryBarsRequest(instrument=SYMBOL, range=history_query().range, period=hist.BAR_PERIOD_DAY, adjustment=hist.ADJUSTMENT_RAW)
        self.assertEqual(len(self.readonly_client().history.QueryBars(req, timeout=3, metadata=BAR_METADATA).bars), 2)
        self.assertEqual(self.term.downloads, [(CODE, '1d', '20240104000000', '20240105235959')])

    def test_batch_returns_every_instrument_once_and_errors_as_a_batch(self):
        from unittest.mock import Mock

        second, empty = '000001.SZ', '510500.SH'
        req = hist.QueryBarsBatchRequest(
            instruments=[common.Instrument(stock_code=code) for code in (CODE, second, empty)],
            range=history_query().range, period=hist.BAR_PERIOD_DAY, adjustment=hist.ADJUSTMENT_RAW)
        original = self.term.get_market_data_ex

        def read(**args):
            frames = original(**args)
            frames[empty] = Frame([])
            return frames

        reads = self.term.get_market_data_ex = Mock(side_effect=read)
        wire = Mock(wraps=self.channel.call)
        self.channel.call = wire
        first = self.call('QueryBarsBatch', req)
        self.assertEqual([(item.instrument.stock_code, len(item.bars)) for item in first.results], [(CODE, 2), (second, 2), (empty, 0)])
        self.assertEqual(self.term.downloads, [
            (code, '1d', '20240104000000', '20240105235959') for code in (CODE, second, empty)])
        reads.assert_called_once()
        self.assertEqual([call.args[0] for call in wire.call_args_list if call.args[0] == 'QueryBars'], ['QueryBars'])

        def download(code, *_):
            if code == second:
                raise RuntimeError('mock QMT download failure')

        self.channel.namespace['_native'].api['download_history_data'] = download
        self.assert_rpc_error('QueryBarsBatch', req, grpc.StatusCode.UNAVAILABLE)
        reads.assert_called_once()

    def test_single_and_batch_use_successful_readback_even_when_original_rows_disappear(self):
        period = hist.BAR_PERIOD_DAY
        query = history_query()
        single_request = hist.QueryBarsRequest(instrument=query.instrument, range=query.range, period=period, adjustment=hist.ADJUSTMENT_RAW)
        batch_request = hist.QueryBarsBatchRequest(
            instruments=[SYMBOL], range=query.range, period=period, adjustment=hist.ADJUSTMENT_RAW)
        one_day = 86400000
        start = datetime.fromtimestamp(MIDNIGHT / 1000, SHANGHAI)
        end = start + timedelta(days=2)
        source = HistorySource(self.sdk)
        expected_download = [(CODE, '1d', '20240104000000', '20240105235959')]
        for readback in ([], [MIDNIGHT + one_day]):
            def read(**args):
                stamps = readback if self.term.downloads else [MIDNIGHT]
                return {CODE: Frame([dict(time=stamp, open=2, high=3, low=1, close=2.1, volume=1, amount=2)
                                     for stamp in stamps])}

            self.term.get_market_data_ex = read
            for rpc, request in (('QueryBars', single_request), ('QueryBarsBatch', batch_request)):
                with self.subTest(rpc=rpc, readback=readback):
                    self.term.downloads.clear()
                    response = self.call(rpc, request)
                    if rpc == 'QueryBarsBatch':
                        item, = response.results
                        rows = item.bars
                    else:
                        rows = response.bars
                    self.assertEqual([bar.time for bar in rows], [stamp // 1000 for stamp in readback])
                    self.assertEqual([(f.name, f.number) for f in response.DESCRIPTOR.fields],
                                     [('results' if rpc == 'QueryBarsBatch' else 'bars', 1)])
                    self.assertEqual(self.term.downloads, expected_download)
            for verify in (False, True):
                with self.subTest(verify=verify, readback=readback):
                    self.term.downloads.clear()
                    result = source.query('SSE.ETF.510300', 'd1', start, end, as_of=end, verify=verify)
                    self.assertEqual([milliseconds(bar.time) for bar in result.bars], readback)
                    self.assertEqual(result.complete, not verify)
                    self.assertEqual(bool(result.gaps), verify)

    def test_shared_wt_history_respects_the_strategy_clock(self):
        class Context:
            size = 1
            clock = 1500

            def stra_get_bars(self, code, period, count):
                from types import SimpleNamespace
                self.request = (code, period, count)
                row = dict(open=9, high=9, low=9, close=9, volume=100, turnover=900)
                return SimpleNamespace(ndarray=[row] * self.size, bartimes=[DAY, DAY + 1][:self.size])

            def stra_get_date(self):
                return DAY + 1

            def stra_get_time(self):
                return self.clock

        source = HistorySource(self.readonly_client())
        context = Context()
        code = 'SSE.ETF.510300'
        start = datetime.fromtimestamp(MIDNIGHT / 1000, SHANGHAI)
        result = source.get_bars(context, code, 'd1', 2, history_start=start)
        self.assertTrue(result.complete)
        self.assertEqual(result.source, 'qmt')
        self.assertEqual([bar.close for bar in result.bars], [2.1, 2.1])
        self.assertEqual(context.request, (code, 'd1', 2))

        self.term.missing = True
        self.term.downloads.clear()
        context.size = 2
        result = source.get_bars(context, code, 'd1', 2, history_start=start)
        self.assertEqual((result.source, result.complete), ('wt', True))
        self.assertEqual([bar.close for bar in result.bars], [9, 9])
        self.channel.namespace['_native'].api['download_history_data'] = lambda *args: self.term.downloads.append(args)
        context.clock = 1459
        result = source.get_bars(context, code, 'd1', 2, history_start=start)
        self.assertFalse(result.complete)
        self.assertEqual(result.source, 'qmt')
        self.assertEqual(result.gaps, ((MIDNIGHT, MIDNIGHT + 1),))
        self.assertEqual(len(self.term.downloads), 1)
        self.term.downloads.clear()
        self.channel.namespace['_native'].api['download_history_data'] = self.term.download

        result = HistorySource(self.sdk).get_bars(context, code, 'd1', 2, history_start=start)
        self.assertFalse(result.complete)  # 截至策略时钟，只有前一个交易日已闭合。
        self.assertEqual([milliseconds(bar.time) for bar in result.bars], [MIDNIGHT])
        self.assertFalse(result.gaps)
        self.assertEqual(self.term.downloads, [(CODE, '1d', '20240104000000', '20240104000000')])

    def test_history_uses_latest_closed_window_even_when_wt_reports_enough_bars(self):
        from types import SimpleNamespace
        a = dict(open=9, high=9, low=9, close=9, volume=100, turnover=900)
        ctx = SimpleNamespace(stra_get_date=lambda: DAY+1, stra_get_time=lambda: 1459,
                              stra_get_bars=lambda *_: SimpleNamespace(ndarray=[a], bartimes=[DAY-1]))
        start = datetime.fromtimestamp(MIDNIGHT / 1000, SHANGHAI)
        result = HistorySource(self.sdk).get_bars(ctx, 'SSE.ETF.510300', 'd1', 1, history_start=start,
                                                 as_of=start.replace(hour=16)+timedelta(days=1))
        self.assertEqual((result.source, result.complete), ('qmt', True))
        self.assertEqual([milliseconds(bar.time) for bar in result.bars], [MIDNIGHT])

    def test_closed_minute_windows_skip_lunch_and_current_bar(self):
        start = datetime.fromtimestamp(OPEN / 1000, SHANGHAI)
        at = start.replace(hour=13, minute=4)
        for period, expected in [('m1', ['13:02', '13:03', '13:04']), ('m5', ['11:20', '11:25', '11:30'])]:
            with self.subTest(period=period):
                result = expected_recent([DAY], period, start, at, 3)
                self.assertEqual([bar.strftime('%H:%M') for bar in result], expected)

    def test_remote_account_observer_needs_only_client_material(self):
        remote = self.work/'remote'
        remote.mkdir()
        output = remote/'account-public.json'
        profile = remote/'account-observer.json'
        profile.write_text(json.dumps(dict(binding_id=BINDING, source_id='offline',
                                          account_environment='simulation')))
        config = json.loads((self.work/'client.json').read_bytes())
        for key in ('key_file', 'cert_file', 'ca_file'):
            original = Path(config[key])
            shutil.copyfile(original, remote/original.name)
            config[key] = original.name
        client_config = remote/'client.json'
        client_config.write_text(json.dumps(config))
        self.assertFalse((remote/'proxy.json').exists())
        with subprocess.Popen([sys.executable, '-B', str(ADAPTER/'examples/account_monitor.py'),
                               '--stubs', STUBS.name, '--account-profile', str(profile),
                               '--client', str(client_config), '--output', str(output)],
                              stdin=subprocess.PIPE, cwd=remote) as observer:
            try:
                deadline = time.monotonic()+10
                while not output.exists() and observer.poll() is None and time.monotonic() < deadline:
                    time.sleep(.05)
                state = json.loads(output.read_bytes())
                self.assertEqual(state['environment'], 'simulation')
                self.assertEqual(set(state['groups']), {'account', 'position', 'order', 'deal'})
                self.assertTrue(state['groups']['account']['rows'])
                self.assertTrue(state['groups']['position']['rows'])
            finally:
                observer.communicate(timeout=10)
        self.assertEqual(observer.returncode, 0)

    def test_shared_wt_history_includes_only_closed_minutes(self):
        source = HistorySource(self.sdk)
        start = datetime.fromtimestamp(OPEN / 1000, SHANGHAI)
        cutoff = start.replace(minute=31)
        result = source.query('SSE.ETF.510300', 'm1', start, start.replace(hour=12), as_of=cutoff)
        self.assertTrue(result.complete)
        self.assertEqual([milliseconds(bar.time) for bar in result.bars], [OPEN + 60000])

    def test_subscription_lifecycle(self):
        snapshot = self.call('GetSnapshot', market.GetSnapshotRequest(instruments=[SYMBOL]))
        self.assertEqual((snapshot.ticks[0].volume,snapshot.ticks[0].bids.levels[0].quantity),(200,300))
        handle = market.Subscription(client_id=self.sdk.identity, subscription_id=uid(), revision=1)
        req = market.SetSubscriptionRequest(subscription=handle,instruments=[SYMBOL])
        self.assertEqual(self.call('SetSubscription',req), handle)
        self.assertEqual(self.call('SetSubscription',req), handle)
        self.assertEqual(len(self.term.handles),1)
        stream = self.call('WatchTicks',market.WatchTicksRequest(subscription=handle))
        self.addCleanup(stream.cancel)
        first = next(stream).batch
        self.assertTrue(first.snapshot_complete)
        self.assertEqual(first.ticks[0], snapshot.ticks[0])
        self.assertTrue(next(stream).HasField('heartbeat'))
        self.channel.worker.submit(self.term.push_tick).result()
        update = next(frame.batch for frame in stream if frame.HasField('batch'))
        self.assertEqual(update.kind,market.QUOTE_BATCH_KIND_INCREMENTAL)
        self.assertEqual((update.ticks[0].time_ms, update.ticks[0].volume),(OPEN+1,300))
        stream.cancel()
        replay = self.call('WatchTicks',market.WatchTicksRequest(subscription=handle,after_cursor=first.cursor))
        try:
            self.assertEqual(next(replay).batch,update)
        finally:
            replay.cancel()
        req.subscription.revision += 1
        req.instruments[0].stock_code = '000001.SZ'
        self.call('SetSubscription',req)
        self.assert_rpc_error('CloseSubscription',handle,FAILED)
        self.call('CloseSubscription',req.subscription)
        self.call('CloseSubscription',req.subscription)
        self.assertFalse(self.term.handles)

    def test_observer_collects_account_through_the_packaged_process(self):
        # 先在替身终端放入一笔委托和成交；采集进程只能查询。
        self.channel.worker.submit(self.term.place, 23, 1101, 'simulated', CODE, 11, 2.1, 200,
                                   BINDING, 1, 'observation-fixture', self.term).result()
        self.channel.worker.submit(self.term.report_fill, self.channel.namespace).result()
        snapshot = self.work/'snapshot.json'
        args = [sys.executable, '-I', '-B', ADAPTER/'examples/account_monitor.py',
                '--pair', self.work, '--client', self.work/'client.json', '--output', snapshot]
        with subprocess.Popen(args, stdin=subprocess.PIPE) as collector:
            try:
                deadline = time.monotonic()+8
                while not snapshot.is_file() and collector.poll() is None and time.monotonic() < deadline:
                    time.sleep(.02)
                frame = json.loads(snapshot.read_bytes())
            finally:
                collector.stdin.close()
                try:
                    collector.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    collector.kill()
                    raise
        self.assertEqual(collector.returncode, 0)
        self.assertEqual(frame['environment'], 'simulation')
        groups = frame['groups']
        self.assertEqual(groups['account']['rows'][0]['fields']['available'], '0')
        self.assertEqual(len(groups['position']['rows']), 2)
        self.assertEqual(groups['order']['rows'][0]['fields']['side'], 48)
        self.assertEqual(groups['deal']['rows'][0]['identity']['m_strTradeID'], 'fill-1')
        self.assertNotIn('simulated', json.dumps(frame))
        self.assertEqual(len(self.term.placed), 1)
        self.assertEqual(self.term.cancelled, [])

    def test_simulated_execution_and_reports(self):
        account = self.call('GetAccount',accounts.AccountRequest(binding_id=BINDING))
        self.assertEqual((account.total_assets,account.available_cash),('1000','0'))
        for name in ('ListOrders','ListFills'):
            result = self.call(name,accounts.AccountListRequest(binding_id=BINDING))
            self.assertFalse(result.info.next_page_token)
            self.assertEqual(len(getattr(result,'orders' if name=='ListOrders' else 'fills')),0)
        self.assert_rpc_error('PlaceLimitOrder',order_request(common.SIDE_BUY),DENIED)
        directory = self.work/'bound-client'
        issued = directory/'issued.pem'
        issue(self.work, initialize(directory), issued, binding=BINDING)
        remote = Client(activate(directory, issued, self.work/'ca.pem', '127.0.0.1', self.port))
        self.addCleanup(remote.close)
        self.assert_rpc_error('PlaceLimitOrder',order_request(common.SIDE_BUY),DENIED,remote.orders.PlaceLimitOrder)
        trade_mode.change(self.work, 'offline', False, True)
        # 两个账户客户端共用模式；过期命令仅记录拒绝回执，未进入模拟柜台。
        expired = order_request(common.SIDE_BUY)
        expired.expires_at_ms = 1
        self.assertEqual(remote.orders.PlaceLimitOrder(expired,timeout=3).phase, 3)
        for side in (common.SIDE_BUY, common.SIDE_SELL):
            req = order_request(side)
            req.quantity = 200
            self.assert_rpc_error('PlaceLimitOrder',req,DENIED,self.readonly_client().orders.PlaceLimitOrder)
            result = self.call('PlaceLimitOrder',req)
            self.assertEqual(result.phase,orders.COMMAND_PHASE_SDK_RETURNED)
            self.assertEqual(self.call('GetCommand',req.key),result)
            self.assertEqual(self.call('PlaceLimitOrder',req),result)
            self.channel.worker.submit(self.term.report_fill,self.channel.namespace).result()
            cancel = orders.CancelOrderRequest(key=orders.CommandKey(expected=TARGET, binding_id=BINDING,command_id=uid()),
                original_command_id=req.key.command_id,broker_order_id=self.term.orders[-1]['m_strOrderSysID'],
                expires_at_ms=req.expires_at_ms)
            self.assert_rpc_error('CancelOrder',cancel,DENIED,self.readonly_client().orders.CancelOrder)
            trade_mode.change(self.work, 'offline', True, False)
            self.assert_rpc_error('CancelOrder',cancel,DENIED)
            self.assertEqual(self.call('GetCommand',req.key),result)
            trade_mode.change(self.work, 'offline', False, True)
            receipt = self.call('CancelOrder',cancel)
            self.assertEqual(receipt.phase,orders.COMMAND_PHASE_SDK_RETURNED)
            self.assertTrue(receipt.cancel_signal_sent)
            self.assertEqual(self.call('CancelOrder',cancel),receipt)
            order = self.term.orders[-1]
            order['m_nOrderStatus'] = 53
            self.channel.worker.submit(self.channel.namespace['order_callback'],self.term,order).result()
        self.assertEqual([x[0] for x in self.term.placed],[23,24])
        self.assertEqual(self.term.cancelled,['broker-1','broker-2'])
        for name,field in [('ListPositions','positions'),('ListOrders','orders'),('ListFills','fills')]:
            page_req = accounts.AccountListRequest(binding_id=BINDING,page_size=1)
            page = self.call(name,page_req)
            self.assertTrue(page.info.next_page_token)
            page_req.page_token = page.info.next_page_token
            last = self.call(name,page_req)
            self.assertFalse(last.info.next_page_token)
            self.assertEqual(len(getattr(last,field)),1)
            self.assertNotEqual(getattr(last,field)[0],getattr(page,field)[0])
        watch = reports.WatchTradeReportsRequest(expected=TARGET, binding_id=BINDING,initial=reports.REPLAY_START_EARLIEST_RETAINED)
        stream = self.call('WatchTradeReports',watch)
        try:
            events = (frame.event for frame in stream if frame.HasField('event'))
            accepted,partial,fill,cancelled = (next(events) for _ in range(4))
            self.assertEqual(accepted.order.broker_order_id,'broker-1')
            self.assertEqual(accepted.order.status,reports.ORDER_STATUS_ACCEPTED)
            self.assertEqual((partial.order.status,partial.order.filled_quantity),
                             (reports.ORDER_STATUS_PARTIALLY_FILLED,100))
            self.assertEqual(fill.fill.execution_id,'fill-1')
            self.assertEqual(fill.command_id,accepted.command_id)
            self.assertEqual(cancelled.order.status,reports.ORDER_STATUS_CANCELED)
        finally:
            stream.cancel()
        watch.after_cursor = partial.cursor
        resumed = self.call('WatchTradeReports',watch)
        try:
            self.assertEqual(next(resumed).event, fill)
        finally:
            resumed.cancel()
        remote_req = order_request(common.SIDE_BUY)
        self.assertEqual(remote.orders.PlaceLimitOrder(remote_req,timeout=3).phase, orders.COMMAND_PHASE_SDK_RETURNED)
        trade_mode.change(self.work, 'offline', True, False)
        self.assert_rpc_error('PlaceLimitOrder',order_request(),DENIED,remote.orders.PlaceLimitOrder)

    def test_business_batch_reads_adjusted_history_in_one_qmt_call(self):
        first = datetime.fromtimestamp(MIDNIGHT / 1000, SHANGHAI)
        spans = first + timedelta(days=2)
        from unittest.mock import Mock
        read = self.term.get_market_data_ex = Mock(wraps=self.term.get_market_data_ex)
        codes = ['SSE.ETF.510300', 'SZSE.STK.000001']
        answer = HistorySource(self.sdk).query_batch(codes, 'd1', first, spans, as_of=spans, adjustment='front_ratio')
        self.assertEqual(list(answer), codes)
        self.assertTrue(all(result.complete and len(result.bars) == 2 for result in answer.values()))
        read.assert_called_once()
        self.assertEqual(read.call_args.kwargs['stock_code'], [CODE, '000001.SZ'])
        self.assertEqual(read.call_args.kwargs['dividend_type'], 'front_ratio')
        closed = HistorySource(self.sdk).query_batch(codes, 'd1', first, spans,
                                                    as_of=first.replace(hour=15), adjustment='front_ratio')
        self.assertTrue(all(result.complete and len(result.bars) == 1 for result in closed.values()))

    def test_daily_suspensions_preserves_only_dates_from_qmt(self):
        from unittest.mock import Mock

        saturday = MIDNIGHT + 2 * 86400000
        read = self.term.get_market_data_ex = Mock(return_value={CODE: Frame([
            dict(time=MIDNIGHT, suspendFlag=0), dict(time=saturday, suspendFlag=1),
        ])})
        calendar = self.term.get_trading_calendar = Mock(side_effect=AssertionError('calendar is caller-owned'))
        result = HistorySource(self.sdk).query_daily_suspensions('SSE.ETF.510300', DAY, DAY+3)
        self.assertEqual(result, {DAY: False, DAY+2: True})
        read.assert_called_once()
        calendar.assert_not_called()
        args = read.call_args.kwargs
        self.assertEqual((args['stock_code'], args['period'], args['dividend_type']), ([CODE], '1d', 'none'))
        self.assertTrue(args['fill_data'])
        self.assertFalse(args['subscribe'])
        self.assertFalse(self.term.downloads)

    def test_minute_sources_share_wire_format_and_skip_only_the_opening_label(self):
        second = common.Instrument(stock_code='000001.SZ')
        broken = set()

        def quotes(**args):
            size = {'1m': 60000, '5m': 300000}[args['period']]
            rows = [dict(time=OPEN + offset * size, open=2, high=3, low=1,
                         close=2.1, volume=1, amount=210) for offset in range(3)]
            empty = dict(time=OPEN, open=0, high=0, low=0, close=0, volume=0, amount=0)
            values = {CODE: rows, second.stock_code: [empty, *rows[1:]]}
            return {code: Frame([values[code][0], dict(rows[1], low=0), rows[2]] if code in broken else values[code])
                    for code in args['stock_code']}

        self.term.get_market_data_ex = quotes
        for period, source_period, size in (
                (hist.BAR_PERIOD_MINUTE, '1m', 60000), (hist.BAR_PERIOD_MINUTE_5, '5m', 300000)):
            with self.subTest(period=source_period):
                end = OPEN + 2 * size + 1
                query = history_query(OPEN, end)
                single = self.call('QueryBars', hist.QueryBarsRequest(
                    instrument=query.instrument, range=query.range, period=period, adjustment=hist.ADJUSTMENT_RAW))
                batch = self.call('QueryBarsBatch', hist.QueryBarsBatchRequest(
                    instruments=[SYMBOL, second], range=query.range, period=period,
                    adjustment=hist.ADJUSTMENT_RAW))
                self.assertEqual([bar.time for bar in single.bars], [(OPEN + n * size) // 1000 for n in (1, 2)])
                for item in batch.results:
                    self.assertEqual(list(item.bars), list(single.bars))
                query.instrument.CopyFrom(second)
                single_empty_open = self.call('QueryBars', hist.QueryBarsRequest(
                    instrument=query.instrument, range=query.range, period=period, adjustment=hist.ADJUSTMENT_RAW))
                self.assertEqual(list(single_empty_open.bars), list(single.bars))
                broken.add(second.stock_code)
                self.assert_rpc_error('QueryBarsBatch', hist.QueryBarsBatchRequest(
                    instruments=[SYMBOL, second], range=query.range, period=period,
                    adjustment=hist.ADJUSTMENT_RAW), grpc.StatusCode.DATA_LOSS)
                broken.clear()

    def test_opening_label_filter_is_specific_to_stock_and_etf_minutes(self):
        from agent.market import encode_bar_response
        index = '000001.SH'
        row = (OPEN, 1., 2., 1., 2., 2**40, 1.)
        for code, period, count in [(CODE, '1m', 0), ('000001.SZ', '5m', 0), (CODE, '1d', 1), (index, '1m', 1)]:
            raw = encode_bar_response([code], {code: [row]}, period, 'single')
            bars = hist.QueryBarsResponse.FromString(raw).bars
            self.assertEqual(len(bars), count)
            if count:
                self.assertEqual(bars[0].volume, 2**40)

    def test_invalid_timestamp_is_rejected_by_agent(self):
        req = hist.QueryBarsRequest(instrument=SYMBOL, range=history_query().range, period=hist.BAR_PERIOD_DAY,
                                    adjustment=hist.ADJUSTMENT_RAW)
        for stamp in (0, -1000, MIDNIGHT + 1):
            self.term.get_market_data_ex = lambda **_: {CODE: Frame([
                dict(time=stamp, open=2, high=3, low=1, close=2, volume=1, amount=200)])}
            self.assert_rpc_error('QueryBars', req, grpc.StatusCode.DATA_LOSS)

    def test_each_request_field(self):
        """每个叶字段都有独立变体和可观察的期望，RPC/字段扩展时强制补例。"""
        trade_mode.change(self.work, 'offline', False, True)
        handle = market.Subscription(client_id=self.sdk.identity, subscription_id=uid(), revision=1)
        sub = market.SetSubscriptionRequest(subscription=handle,instruments=[SYMBOL])
        self.call('SetSubscription',sub)
        placed = order_request()
        self.assertEqual(self.call('PlaceLimitOrder',placed).phase,orders.COMMAND_PHASE_SDK_RETURNED)
        place = order_request()
        cancel = orders.CancelOrderRequest(key=dict(command_id=uid(), binding_id=BINDING, expected=TARGET),
            original_command_id=placed.key.command_id,broker_order_id='broker-1',expires_at_ms=place.expires_at_ms)
        q = history_query()
        request = dict(GetInstrument=SYMBOL,GetTradingDays=ref.TradingDaysRequest(exchange='SH',first_day=DAY,last_day=DAY),
            ListInstruments=ref.ListInstrumentsRequest(),
            QueryBars=hist.QueryBarsRequest(instrument=SYMBOL, range=q.range,
                                             period=hist.BAR_PERIOD_DAY, adjustment=hist.ADJUSTMENT_RAW),
            QueryBarsBatch=hist.QueryBarsBatchRequest(instruments=[SYMBOL], range=q.range, period=hist.BAR_PERIOD_DAY,
                                                     adjustment=hist.ADJUSTMENT_RAW),
            QueryDailySuspensions=hist.QueryDailySuspensionsRequest(instrument=SYMBOL, first_day=DAY, last_day=DAY),
            QueryTicks=hist.QueryTicksRequest(query=q),QueryAdjustmentFactors=q,
            GetSnapshot=market.GetSnapshotRequest(instruments=[SYMBOL]),SetSubscription=sub,
            WatchTicks=market.WatchTicksRequest(subscription=handle),CloseSubscription=handle,
            GetAccount=accounts.AccountRequest(binding_id=BINDING),PlaceLimitOrder=place,CancelOrder=cancel,
            GetCommand=placed.key,WatchTradeReports=reports.WatchTradeReportsRequest(expected=TARGET, binding_id=BINDING,initial=1))
        for name in ('ListPositions','ListOrders','ListFills'):
            request[name] = accounts.AccountListRequest(binding_id=BINDING)
        account = [('binding_id','foreign',DENIED)]
        key = [('key.binding_id','foreign',DENIED),('key.command_id','bad-id',INVALID)]
        subscription = [('client_id',uid(),DENIED),('subscription_id','invalid',INVALID),('revision',0,INVALID)]
        paging = [('page_token',b'unissued',STALE),('page_size',-1,'unsigned'),
                  ('page_size',2**32,'unsigned'),('page_size',2**32-1,'page')]
        window = [('instrument.stock_code','SSE.510300',INVALID),('range.start_ms',0,INVALID),
                  ('range.end_ms',MIDNIGHT,INVALID)] + paging
        def prefix(path, cases):
            return [(path+k,v,expected) for k,v,expected in cases]
        bars = [('period',x,INVALID) for x in (0,123)]+[('adjustment',x,INVALID) for x in (0,123)]
        cases = dict(GetInstrument=[('stock_code','510300.sh',INVALID)],
            ListInstruments=paging,
            GetTradingDays=[('exchange','SE',INVALID),('first_day',DAY+1,INVALID),('last_day',DAY-1,INVALID)],
            QueryBars=window[:3]+bars+[('as_of_ms', -1, INVALID)],
            QueryBarsBatch=[('instruments.stock_code', '510300', INVALID),
                            ('range.start_ms', 0, INVALID), ('range.end_ms', MIDNIGHT, INVALID),
                            ('period', 0, INVALID), ('adjustment', 0, INVALID), ('as_of_ms', -1, INVALID)],
            QueryDailySuspensions=[('instrument.stock_code', '510300', INVALID),
                                   ('first_day', 0, INVALID), ('last_day', DAY-1, INVALID)],
            QueryTicks=prefix('query.',window),QueryAdjustmentFactors=window,
            GetSnapshot=[('instruments.stock_code','510300',INVALID)],
            SetSubscription=prefix('subscription.',subscription)+[('instruments.stock_code','510300',INVALID),
                                                                  ('markets','SH',INVALID)],
            WatchTicks=prefix('subscription.',subscription)+[('after_cursor',b'unknown',STALE),
                                                            ('accept_capture_gaps',True,'snapshot')],
            CloseSubscription=subscription,GetAccount=account,
            GetCommand=account+[('command_id','bad-id',INVALID),('command_id',uid(),grpc.StatusCode.NOT_FOUND)],
            WatchTradeReports=account+[('initial',0,INVALID),('initial',99,INVALID),('after_cursor',b'unknown',STALE)],
            PlaceLimitOrder=key+[('instrument.stock_code','510300',INVALID),('side',0,INVALID),('side',99,INVALID),
                ('quantity',0,INVALID),('quantity',2**53,INVALID),('limit_price','-1',INVALID),
                ('limit_price','1e2',INVALID),('client_order_id','',INVALID),('client_tag','x'*64,INVALID),
                ('expires_at_ms',0,'expired')],
            CancelOrder=key+[('original_command_id','bad-id',INVALID),('original_command_id',uid(),FAILED),
                            ('broker_order_id','',INVALID),('expires_at_ms',0,'expired')])
        for name in ('ListPositions','ListOrders','ListFills'):
            cases[name] = account+paging
        cases['GetRuntimeInfo'] = []
        for method, location in [('GetCommand', ''), ('WatchTradeReports', ''),
                                 ('PlaceLimitOrder', 'key.'), ('CancelOrder', 'key.')]:
            cases[method] = cases[method] + prefix(location + 'expected.', [
                ('source_id', 'wrong-source', FAILED), ('binding_id', 'wrong-binding', FAILED),
                ('active_trade_route', 'local_paper', FAILED), ('route_epoch', 2, FAILED),
                ('paper_ledger_generation', 'wrong-ledger', FAILED)])
        self.assertEqual(set(cases), set(self.descriptors))
        for name, variants in cases.items():
            method = self.descriptors[name]
            self.assertEqual({k for k,_,_ in variants},set(leaves(method.input_type)), name)
            for field, value, expected in variants:
                with self.subTest(rpc=name,field=field,value=value):
                    req = GetMessageClass(method.input_type)()
                    req.CopyFrom(request[name])
                    target = req
                    parts = field.split('.')
                    for part in parts[:-1]:
                        desc = target.DESCRIPTOR.fields_by_name[part]
                        target = getattr(target,part)
                        if desc.label == desc.LABEL_REPEATED:
                            target = target[0]
                    if expected == 'unsigned':
                        with self.assertRaises(ValueError):
                            setattr(target,parts[-1],value)
                        continue
                    leaf = target.DESCRIPTOR.fields_by_name[parts[-1]]
                    if leaf.label == leaf.LABEL_REPEATED:
                        getattr(target, parts[-1]).append(value)
                    else:
                        setattr(target,parts[-1],value)
                    if expected == 'page':
                        result = self.call(name,req)
                        self.assertFalse((result if name == 'ListInstruments' else result.info).next_page_token)
                    elif expected == 'snapshot':
                        stream = self.call(name, req)
                        try:
                            first = next(stream).batch
                            self.assertTrue(first.snapshot_complete)
                            self.assertFalse(first.capture_gap)
                        finally:
                            stream.cancel()
                    elif expected == 'expired':
                        receipt = self.call(name,req)
                        self.assertEqual((receipt.phase,receipt.reason_code),
                                         (orders.COMMAND_PHASE_NOT_CALLED,'deadline_expired'))
                    else:
                        self.assert_rpc_error(name, req, expected)
        self.assertEqual(len(self.term.placed),1)
        self.assertFalse(self.term.cancelled)

    def test_two_clients_share_one_terminal_subscription(self):
        directory = self.work/'second'
        issued = directory/'issued.pem'
        issue(self.work, initialize(directory), issued)
        other = Client(activate(directory, issued, self.work/'ca.pem', '127.0.0.1', self.port))
        self.addCleanup(other.close)
        first = market.Subscription(client_id=self.sdk.identity, subscription_id=uid(), revision=1)
        second = market.Subscription(client_id=other.identity, subscription_id=first.subscription_id, revision=1)
        for client, handle in [(self.sdk,first),(other,second)]:
            client.market.SetSubscription(market.SetSubscriptionRequest(subscription=handle,instruments=[SYMBOL]),timeout=3)
        self.assertEqual(len(self.term.handles),1)
        self.assert_rpc_error('CloseSubscription',second,DENIED)
        self.call('CloseSubscription',first)
        self.assertEqual(len(self.term.handles),1)
        # 第二份凭据只签发行情权限，不能借同名订阅读取账户。
        with self.assertRaises(grpc.RpcError) as error:
            other.accounts.GetAccount(accounts.AccountRequest(binding_id=BINDING),timeout=3)
        self.assertEqual(error.exception.code(),DENIED)
        stream = other.market.WatchTicks(market.WatchTicksRequest(subscription=second),timeout=3)
        try:
            self.assertTrue(next(stream).batch.snapshot_complete)
            self.channel.worker.submit(self.term.push_tick).result()
            update = next(f.batch for f in stream if f.HasField('batch'))
            self.assertEqual(update.ticks[0].time_ms,OPEN+1)
        finally:
            stream.cancel()
        other.market.CloseSubscription(second,timeout=3)
        self.assertFalse(self.term.handles)

    def test_account_scope_passes_price_and_quantity_to_terminal(self):
        trade_mode.change(self.work, 'offline', False, True)
        req = order_request()
        req.quantity = 99
        req.limit_price = '2.1001'
        self.assertEqual(self.call('PlaceLimitOrder',req).phase, orders.COMMAND_PHASE_SDK_RETURNED)
        self.assertEqual(self.term.placed[0][:4], (23,CODE,2.1001,99))

    def test_order_and_broker_callbacks(self):
        trade_mode.change(self.work, 'offline', False, True)
        req = order_request()
        req.ClearField('client_tag')
        self.assertEqual(self.call('PlaceLimitOrder',req).phase,orders.COMMAND_PHASE_SDK_RETURNED)
        self.assertEqual(self.term.placed[0][:4],(23,CODE,2.1,100))
        changed = orders.PlaceLimitOrderRequest()
        changed.CopyFrom(req)
        changed.quantity = 200
        self.assert_rpc_error('PlaceLimitOrder',changed,grpc.StatusCode.ALREADY_EXISTS)
        changed.key.command_id = uid()
        self.assert_rpc_error('PlaceLimitOrder',changed,grpc.StatusCode.ALREADY_EXISTS)
        self.assertEqual(len(self.term.placed),1)
        def callbacks():
            env = self.channel.namespace
            self.term.report_fill(env)
            env['deal_callback'](self.term,self.term.fills[-1])  # 相同成交重送。
            env['order_callback'](self.term,dict(self.term.orders[-1],m_strAccountID='other'))
            env['orderError_callback'](self.term,dict(accountID=self.term.account,opType=23),'private text')
        self.channel.worker.submit(callbacks).result()
        stream = self.call('WatchTradeReports',reports.WatchTradeReportsRequest(expected=TARGET, binding_id=BINDING,initial=1))
        try:
            events = (frame.event for frame in stream if frame.HasField('event'))
            accepted,filled,execution,rejected = (next(events) for _ in range(4))
            self.assertEqual(accepted.order.status,reports.ORDER_STATUS_ACCEPTED)
            self.assertEqual(filled.order.status,reports.ORDER_STATUS_FILLED)
            self.assertEqual(execution.fill.quantity,100)
            self.assertEqual(rejected.rejection.reason_code,'qmt_order_error')
        finally:
            stream.cancel()
        cancel = orders.CancelOrderRequest(key=dict(command_id=uid(), binding_id=BINDING, expected=TARGET),
            original_command_id=req.key.command_id,broker_order_id='broker-1',expires_at_ms=req.expires_at_ms)
        self.assertEqual(self.call('CancelOrder',cancel).phase,orders.COMMAND_PHASE_NOT_CALLED)
        self.assertFalse(self.term.cancelled)


class HistoryTransport(unittest.TestCase):
    def memory_sessions(self):
        from types import SimpleNamespace
        from guanheng_qmt_shm_agent import builtin_shm as shm
        from guanheng_qmt_shm_agent.protocol import Session

        profile = SimpleNamespace(agent_slots=2, max_frame=65536, slot_bytes=65600, profile_hash=b'x'*32)
        view = bytearray(shm.HEADER_BYTES + 3 * profile.slot_bytes)
        secret, generation = b'k'*32, uuid4().bytes
        view[:56] = shm.MAGIC + generation + profile.profile_hash
        view[56:88] = shm._mac(secret, b'header', bytes(view[:56]))
        host, agent = [shm.BuiltinMemoryFramer(view, profile, secret, generation, role)
                       for role in ('host', 'agent')]
        until = time.monotonic() + 2
        agent.begin_join(until)
        host.wait_peer(until)
        agent.try_join(until)
        route = dict(route_id='test', executor_id='offline', route_epoch=1)
        sender = Session(agent, secret, route, 'agent', generation.hex())
        receiver = Session(host, secret, route, 'host', generation.hex())
        a, h = sender.handshake_steps(), receiver.handshake_steps({})
        next(a)
        _, challenge = next(h)
        next(h)
        _, response = a.send(challenge)
        next(a)
        _, ready = h.send(response)
        with self.assertRaises(StopIteration):
            a.send(ready)
        with self.assertRaises(StopIteration):
            next(h)
        return sender, receiver

    def test_authenticated_binary_roundtrip_with_shared_memory_slots(self):
        from guanheng_qmt_shm_agent.protocol import ProtocolError, wire_bytes, wire_message

        sender, receiver = self.memory_sessions()
        until = time.monotonic() + 2
        for body in (b'', bytes(range(256)) * 128, b'abc'):
            packet = dict(id=uid(), v=1, result=dict(shape='single', protobuf=body))
            payload = sender.outgoing(packet)
            raw = wire_bytes(payload)
            self.assertTrue(raw.endswith(body))
            with self.assertRaises(ProtocolError):
                receiver.incoming(wire_message(raw + b'x'))
            sender.send(packet, until)
            self.assertEqual(receiver.receive(until), packet)

    def test_collection_wire_handshake_window_and_empty_batch(self):
        from types import SimpleNamespace
        from guanheng_qmt_shm_agent.builtin_shm import HISTORY_WIRE, QUOTE_WIRE, PIPELINED_PROFILE_SCHEMA
        from guanheng_qmt_shm_agent.protocol import ProtocolError, wire_bytes, wire_message
        from shm.channel import Channel, _QuotePoll, quote_rows

        sender, receiver = self.memory_sessions()
        profile = dict(operations=['PollQuotes'], collection={'symbols': [CODE]})
        env = AgentChannel(profile, ADAPTER)
        self.addCleanup(env.worker.shutdown)
        ns = env.namespace
        transport = dict(schema_version=PIPELINED_PROFILE_SCHEMA, agent_slots=2)
        ns['_settings']['transport'] = transport
        ns['init'](env.terminal)
        rows = ns['_native'].events
        for n in range(3):
            rows.append(dict(instrument={'stock_code': CODE}, time_ms=OPEN+n, volume=2**54+n))
        channel = Channel.__new__(Channel)
        channel.settings = dict(io_seconds=2, profile=profile, transport=transport)
        deadline = time.monotonic()+2

        def send(packet, until):
            receiver.send(packet, until)
            req = sender.receive(until)
            ns['_open_quote_poll'](req)
            while ns['_pending_reads']:
                reply = ns['_quote_part'](ns['_pending_reads'].pop())
                raw = wire_bytes(reply)
                self.assertTrue(raw.startswith(b'QTIK1'))
                with self.assertRaises(ProtocolError):
                    wire_message(b'QBAR1' + raw[5:])
                sender.send(reply, until)

        req = channel._packet('PollQuotes', {'count': 1}, deadline)
        self.assertEqual(ns['_dispatch'](req)['error'], 'FAILED_PRECONDITION')
        self.assertEqual(len(rows), 3)
        caps = dict(history_wire=HISTORY_WIRE, quote_wire=QUOTE_WIRE)
        self.assertEqual(ns['_dispatch'](channel._packet('Ping', caps, deadline))['result'], caps)
        poll = _QuotePoll()
        session = SimpleNamespace(send=send, receive=receiver.receive)
        channel._quote_window(session, 'PollQuotes', dict(count=1, reply_slots=2), deadline, poll)
        self.assertEqual([batch[0].volume for batch in poll.batches(deadline)], [2**54, 2**54+1])
        self.assertEqual(quote_rows(ns['_dispatch'](req)['result'], True)[0].volume, 2**54+2)
        self.assertEqual(ns['_dispatch'](req)['result'], dict(shape='ticks', protobuf=b''))
        ns['_settings']['max_frame'] = 1024
        rows.append(dict(time_ms=OPEN))
        self.assertEqual(ns['_dispatch'](req)['error'], 'RESOURCE_EXHAUSTED')
        ns['stop'](env.terminal)
        self.assertFalse(ns['_quotes_ready'])

    def test_channel_and_agent_exchange_binary_results_in_separate_ticks(self):
        import threading
        from concurrent.futures import Future
        from types import SimpleNamespace
        from guanheng_qmt_shm_agent.builtin_shm import HISTORY_WIRE, PIPELINED_PROFILE_SCHEMA
        from guanheng_qmt_shm_agent.source_connection import SourceConnection
        from shm.channel import Channel, _RequestQueue

        sender, receiver = self.memory_sessions()
        transport = dict(schema_version=PIPELINED_PROFILE_SCHEMA, agent_slots=2)
        env = AgentChannel(dict(operations=['QueryBars'], bar_volume_scale=100,
                                calendar_coverage={'SH': [DAY, DAY+1]}), ADAPTER)
        self.addCleanup(env.worker.shutdown)
        ns = env.namespace
        ns['_settings']['transport'] = transport
        ns['init'](env.terminal)
        link = SourceConnection.__new__(SourceConnection)
        link.session, link.phase = sender, 'live'
        link.pending, link.closed, link.stop = None, False, threading.Event()
        link.owner, link.receive_deadline = threading.get_ident(), time.monotonic() + 2
        link.budget = SimpleNamespace(io_seconds=2)
        ns['_link'] = link
        ticks = []

        def send(packet, until):
            receiver.send(packet, until)
            ticks.append(packet['op'])
            ns['agent_tick'](env.terminal)

        session = SimpleNamespace(send=send, receive=receiver.receive)
        channel = Channel.__new__(Channel)
        channel.settings = dict(io_seconds=2, transport=transport, profile={}, max_frame=65536)
        channel.pending = _RequestQueue(2)
        deadline = time.monotonic() + 2
        caps = channel._request(session, 'Ping', dict(history_wire=HISTORY_WIRE), deadline)
        self.assertEqual(caps, dict(history_wire=HISTORY_WIRE))
        channel.history_wire, channel._quotes_active = True, False
        single, batch = Future(), Future()
        for shape, target in [('single', single), ('batch', batch)]:
            args = dict(as_of_ms=OPEN+120001, codes=[CODE], bar_shape=shape, period='1m',
                        adjustment='none', start_ms=OPEN, end_ms=OPEN + 120001)
            channel.pending.put_nowait(('QueryBars', args, deadline, target))
        channel._exchange(session)
        self.assertFalse(batch.done())
        channel._exchange(session)
        a = hist.QueryBarsResponse.FromString(single.result(timeout=0)['protobuf'])
        b = hist.QueryBarsBatchResponse.FromString(batch.result(timeout=0)['protobuf'])
        self.assertEqual(ticks, ['Ping', 'QueryBars', 'QueryBars'])
        self.assertEqual(len(env.terminal.downloads), 2)
        self.assertEqual(len(a.bars), 2)
        self.assertEqual(list(a.bars), list(b.results[0].bars))

    def test_window_budget_expiry_and_blocked_publish(self):
        from types import SimpleNamespace
        from unittest.mock import Mock
        from guanheng_qmt_shm_agent.builtin_shm import PendingIO, PIPELINED_PROFILE_SCHEMA

        for slow, blocked in ((False, False), (True, False), (False, True)):
            with self.subTest(slow=slow, blocked=blocked):
                env = AgentChannel(dict(operations=[]), ADAPTER)
                self.addCleanup(env.worker.shutdown)
                ns = env.namespace
                ns['_settings']['transport'] = dict(schema_version=PIPELINED_PROFILE_SCHEMA, agent_slots=8)
                clock = [0.]
                replies = []
                calls = []

                def invoke(op, args):
                    calls.append(op)
                    if slow:
                        clock[0] += .3
                    return {}

                def send(value, credit):
                    if blocked and not replies:
                        replies.append(None)
                        raise PendingIO()
                    replies.append(value)

                ops = ('QueryDailySuspensions', 'QueryAdjustmentFactors')
                children = [dict(op=op, id=str(i), v=1, args={}, expires_ms=200) for i, op in enumerate(ops)]
                req = dict(op='ReadWindow', id='r', v=1, args=dict(requests=children), expires_ms=200)
                link = Mock()
                link.receive.return_value = req
                link.send.side_effect = send
                ns.update(_closed=False, _link=link, _native=SimpleNamespace(call=invoke),
                          time=SimpleNamespace(monotonic=lambda: clock[0], time=lambda: clock[0]))
                with self.assertRaises(ValueError):
                    ns['_open_window'](req)
                ns['_history_ready'] = True
                for denied in ('CancelOrder', 'QueryBars'):
                    with self.assertRaises(ValueError):
                        ns['_open_window'](dict(req, args=dict(requests=[children[0], dict(children[1], op=denied)])))
                ns['agent_tick'](None)
                if slow or blocked:
                    self.assertEqual(calls, [ops[0]])
                    ns['agent_tick'](None)
                self.assertEqual(calls, [ops[0]] if slow else list(ops))
                self.assertEqual([r['id'] for r in replies if r], ['0', '1'])
                self.assertEqual(replies[-1].get('error'), 'DEADLINE_EXCEEDED' if slow else None)
                link.receive.assert_called_once()

    def test_channel_selects_history_windows_and_fair_quote_polling(self):
        from concurrent.futures import Future
        from unittest.mock import Mock
        from guanheng_qmt_shm_agent.builtin_shm import PIPELINED_PROFILE_SCHEMA
        from shm.channel import Channel, _RequestQueue

        for supported, active, slots, trade in ((True, False, 2, False), (True, True, 2, False),
                                                 (False, False, 2, False), (True, False, 1, False),
                                                 (True, False, 2, True)):
            channel = Channel.__new__(Channel)
            channel.history_wire, channel._quotes_active = supported, active
            transport = dict(schema_version=PIPELINED_PROFILE_SCHEMA, agent_slots=slots) if slots > 1 else {}
            channel.settings = dict(io_seconds=1, transport=transport, profile={'trade_binding': trade}, max_frame=8192)
            pending = channel.pending = _RequestQueue(2)
            targets = [Future(), Future()]
            for target in targets:
                pending.put_nowait(('QueryDailySuspensions', {}, time.monotonic()+2, target))
            session = Mock()
            def receive(_until):
                packet = session.send.call_args.args[0]
                child = packet['args']['requests'][session.receive.call_count-1] if packet['op']=='ReadWindow' else packet
                return dict(v=1, id=child['id'], result={})
            session.receive.side_effect = receive
            channel._exchange(session)
            self.assertTrue(targets[0].done())
            self.assertEqual(targets[1].done(), supported and not active and slots > 1 and not trade)
        queue = _RequestQueue(2)
        queue.put_nowait(('QueryBars',))
        queue.put_nowait(('QueryAdjustmentFactors',))
        queue.put_poll(('PollQuotes',))
        self.assertEqual(queue.get_nowait()[0], 'PollQuotes')
        queue.put_poll(('PollQuotes',))
        self.assertEqual(queue.get_nowait()[0], 'QueryBars')
        self.assertEqual(queue.get_nowait()[0], 'PollQuotes')
        self.assertEqual(queue.get_nowait()[0], 'QueryAdjustmentFactors')
