"""真实 SDK/gRPC 编解码、原七字段 QMT Frame、闭合窗口和补数回读。"""
import importlib.util
import queue
import sys
import threading
import tempfile
import time
import unittest
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import grpc

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT/'src/QmtAdapters'), str(ROOT/'connectors/qmt_shm/agent')]
from proxy.generate import generate

generated = tempfile.TemporaryDirectory()
assert generate(Path(generated.name)) == 0
sys.path.insert(0,generated.name)
from proxy.services import SH, Services
from shm.channel import Channel, SourceError, SourceQueueFull
from unittest.mock import Mock, patch
from qmt.proxy.v1 import history_pb2 as h, history_pb2_grpc as g
from agent.market import Source
from history.bars import BAR_METADATA, HistoryProtocolError, HistorySource, milliseconds

class Frame:
    columns = ('time','open','high','low','close','volume','amount')
    def __init__(self, rows):
        self.rows = rows
    def __len__(self):
        return len(self.rows)
    def itertuples(self, **kwargs):
        return iter(self.rows)

class Fixture:
    history_wire = True

    def __init__(self):
        self.rows = []
        self.calls = []
        self.downloads = 0
    def get_market_data_ex(self, **kw):
        self.calls.append(kw)
        return {'510300.SH':Frame(self.rows)}
    def download(self, *args):
        self.downloads += 1
        self.rows = [(stamp,2,4,1,3,5,15) for stamp in (1704240000000,1704326400000)]
    def call(self, op, args, deadline):
        # 原 QMT 线程在此替身上即构造和调用 Source 的线程。
        source = Source(self,dict(operations=['QueryBars','GetTradingDays'],
            calendar_coverage={'SH':[20240101,20241231]},bar_volume_scale=100),dict(get_trading_calendar=lambda *a: ['20240103','20240104'], download_history_data=self.download))
        return source.call(op,args)

class TestHistory(unittest.TestCase):
    def test_fullpush_history_allows_prior_day_queries_during_work_hours(self):
        channel = Fixture()
        code = '510300.SH'
        closes = (20261001, 20261002)
        legacy = dict(calendar_coverage=dict(SH=(20260101, 20261231), SZ=(20260101, 20261231)),
                      calendar_weekday_closures=dict(SH=closes, SZ=closes))
        cfg = dict(page_size=512, page_ttl_seconds=2, max_page_tokens=3, rpc_timeout_seconds=5, source_id='test',
                   channel={'profile': dict(legacy, operations=['QueryBars'])})
        service = Services(channel, cfg)
        service.collection_symbols = {code}
        service.authorize_collection = Mock()
        channel.call = Mock(side_effect=lambda op, args, deadline: dict(shape=args['bar_shape'], protobuf=b''))
        fields = dict(period=h.BAR_PERIOD_DAY, adjustment=h.ADJUSTMENT_RAW)
        bounds = dict(start_ms=1790697600000, end_ms=1790784000000)
        single = h.QueryBarsRequest(instrument=dict(stock_code=code), range=bounds, **fields)
        batch = h.QueryBarsBatchRequest(instruments=[dict(stock_code=code)], range=bounds, **fields)
        context, principal = Mock(time_remaining=lambda: 5, invocation_metadata=lambda: BAR_METADATA), {'client_id': 'fixture'}
        cfg['runtime_calendar'] = dict(legacy, version='reviewed')
        for method, request in ((Services.QueryBars, single), (Services.QueryBarsBatch, batch)):
            for day in (1, 9):  # 国庆休市日和正常交易日的上海时间 11:00。
                now = datetime(2026, 10, day, 3, tzinfo=timezone.utc)
                with self.subTest(rpc=method.__name__, date=now):
                    service.authorize_collection.reset_mock()
                    with patch('proxy.services.datetime', wraps=datetime) as clock:
                        clock.now.return_value = now.astimezone(SH)
                        method.__wrapped__(service, request, context, principal)
                    service.authorize_collection.assert_called_once()

    def test_both_profiles_admit_history_without_a_business_lock(self):
        cfg = dict(workers=1, page_size=512, page_ttl_seconds=2, max_page_tokens=3, source_id='test', rpc_timeout_seconds=5,
                   channel={'profile': {'operations': ['QueryBars']}})
        service = Services(Fixture(), cfg)
        service.trading_days = Mock(return_value={'days': []})
        service.channel.call = Mock(wraps=service.channel.call)
        req = h.QueryBarsBatchRequest(instruments=[{'stock_code': '510300.SH'}], period=h.BAR_PERIOD_DAY,
                                      adjustment=h.ADJUSTMENT_RAW,
                                      range={'start_ms': 1704211200000, 'end_ms': 1704384000000})
        context = Mock(time_remaining=lambda: 5, invocation_metadata=lambda: BAR_METADATA)
        context.abort.side_effect = RuntimeError('RPC aborted')
        call = lambda: Services.QueryBarsBatch.__wrapped__(service, req, context, {'client_id': 'fixture'})
        for scope in (None, {'510300.SH'}):
            service.collection_symbols = scope
            self.assertEqual(h.QueryBarsBatchResponse.FromString(call()).results[0].instrument.stock_code, '510300.SH')
        context.abort.assert_not_called()
        self.assertEqual(service.channel.call.call_count, 2)

    def test_local_queue_full_does_not_split_but_oversized_source_frames_do(self):
        channel = Channel.__new__(Channel)
        channel.lock = threading.Lock()
        channel.stop = threading.Event()
        channel.ready = threading.Event()
        channel.ready.set()
        channel.pending = queue.Queue(maxsize=1)
        channel.pending.put('existing-request')
        service = Services(channel, dict(workers=1,max_page_tokens=1,page_ttl_seconds=1))
        deadline = time.monotonic() + 2
        args = dict(start_ms=1, end_ms=5)
        channel.call = Mock(wraps=channel.call)
        with self.assertRaisesRegex(SourceQueueFull, 'RESOURCE_EXHAUSTED'):
            service.read_range('QueryTicks',args,deadline)
        channel.call.assert_called_once_with('QueryTicks',args,deadline)

        def oversized(op,window,until):
            self.assertEqual(until,deadline)
            if window['end_ms']-window['start_ms']>2:
                raise SourceError('RESOURCE_EXHAUSTED')
            return list(range(window['start_ms'],window['end_ms']))

        channel.call = Mock(side_effect=oversized)
        self.assertEqual(service.read_range('QueryTicks',args,deadline),[1,2,3,4])
        self.assertEqual(channel.call.call_count,3)

    def test_late_history_reply_does_not_retire_the_connection(self):
        from concurrent.futures import Future
        from shm.channel import _RequestQueue

        link = Channel.__new__(Channel)
        link.settings = dict(io_seconds=5, profile={}, max_frame=65536)
        link.pending = _RequestQueue()
        clock = [100.]
        sent = []

        def receive(deadline):
            clock[0] += .08
            if clock[0] > deadline:
                raise TimeoutError()
            return dict(v=1, id=sent[-1]['id'], result=len(sent))

        session = SimpleNamespace(send=lambda packet, _: sent.append(packet), receive=receive)
        first, second = Future(), Future()
        link.pending.put(('QueryBars', {}, 100.02, first))
        link.pending.put(('QueryBars', {}, 103., second))
        with patch('shm.channel.time.monotonic', side_effect=lambda: clock[0]), patch('shm.channel.time.time', return_value=1000):
            link._exchange(session)
            self.assertEqual(first.exception().code, 'DEADLINE_EXCEEDED')
            self.assertLessEqual(sent[0]['expires_ms'], 1000020)
            link._exchange(session)
            self.assertEqual(second.result(), 2)
            self.assertEqual(len(sent), 2)

            # A short-read window also drains all replies, but transport failure still propagates.
            a, b = Future(), Future()
            replies = iter([0, 1])
            def window_reply(deadline):
                clock[0] += .08
                if clock[0] > deadline:
                    raise TimeoutError()
                req = sent[-1]['args']['requests'][next(replies)]
                return dict(v=1, id=req['id'], result=True)
            session.receive = window_reply
            link._read_window(session, [('QueryDailySuspensions', {}, clock[0]+.01, a),
                                        ('QueryAdjustmentFactors', {}, clock[0]+.02, b)])
            self.assertEqual([f.exception().code for f in (a, b)], ['DEADLINE_EXCEEDED'] * 2)
            session.receive = receive
            link.settings['io_seconds'] = .05
            with self.assertRaises(TimeoutError):
                link._request(session, 'QueryBars', {}, clock[0]+1)

    def test_grpc_cancel_skips_queued_history_without_dispatch(self):
        from proxy.server import create_server
        from shm.channel import _RequestQueue

        link = Channel.__new__(Channel)
        link.lock, link.stop, link.ready = threading.Lock(), threading.Event(), threading.Event()
        link.ready.set()
        link.history_wire = True
        link._quotes_active = False
        link.pending = _RequestQueue(2)
        link.settings = dict(io_seconds=2, profile={})
        cfg = dict(workers=3, page_ttl_seconds=2, max_page_tokens=3, rpc_timeout_seconds=5,
                   channel=dict(profile=dict(operations=['QueryBars'])))
        service = Services(link, cfg)
        service.principal = lambda ctx: dict(client_id='fixture')
        server = create_server(cfg)
        g.add_HistoryServiceServicer_to_server(service, server)
        port = server.add_insecure_port('127.0.0.1:0')
        server.start()
        try:
            with grpc.insecure_channel('127.0.0.1:'+str(port)) as client:
                stub = g.HistoryServiceStub(client)
                req = h.QueryBarsRequest(period=h.BAR_PERIOD_DAY, adjustment=h.ADJUSTMENT_RAW)
                req.instrument.stock_code = '510300.SH'
                req.range.start_ms, req.range.end_ms = 1704211200000, 1704384000000
                rpc = stub.QueryBars.future(req, timeout=5, metadata=BAR_METADATA)
                with link.pending.not_empty:
                    self.assertTrue(link.pending.not_empty.wait_for(lambda: link.pending.queue, 2))
                    future = link.pending.queue[0][-1]
                cancelled = threading.Event()
                future.add_done_callback(lambda _: cancelled.set())
                self.assertTrue(rpc.cancel())
                self.assertTrue(cancelled.wait(2))
                self.assertTrue(future.cancelled())
                session = Mock()
                link._exchange(session)
                session.send.assert_not_called()
        finally:
            server.stop(0).wait()

    def test_small_frame_splits_minutes_within_one_day_only_on_bar_limit(self):
        start = datetime(2024, 1, 4, 9, 31, tzinfo=SH)
        end = start.replace(minute=35)
        error = grpc.RpcError()
        error.code = lambda: grpc.StatusCode.RESOURCE_EXHAUSTED
        trailers = BAR_METADATA + (('x-qmt-as-of-ms', str(milliseconds(end))),)
        error.trailing_metadata = lambda: trailers + (('x-qmt-error-code', 'BAR_LIMIT'),)

        limit = 120000

        def read(req, timeout, metadata):
            bounds = req.range
            if bounds.end_ms - bounds.start_ms > limit:
                raise error
            return (h.QueryBarsResponse(bars=[dict(time=t//1000) for t in
                    range(bounds.start_ms, bounds.end_ms, 60000)]),
                    SimpleNamespace(trailing_metadata=lambda: trailers))

        rpc = Mock(side_effect=read)
        history = SimpleNamespace(QueryBars=SimpleNamespace(with_call=rpc))
        source = HistorySource(SimpleNamespace(history=history, timeout=5))
        bars = source.query('SSE.510300', 'm1', start, end, as_of=end).bars
        self.assertEqual([bar.time.minute for bar in bars], [31, 32, 33, 34])
        self.assertEqual(rpc.call_count, 3)
        error.trailing_metadata = lambda: (('x-qmt-error-code', 'WORKERS_BUSY'),)
        with self.assertRaises(grpc.RpcError):
            source.query('SSE.510300', 'm1', start, end, as_of=end)
        self.assertEqual(rpc.call_count, 4)

        # 右界只比末根标签晚 1 ms。向下取整的中点与左界相同时仍能拆成两个分钟段。
        error.trailing_metadata = lambda: trailers + (('x-qmt-error-code', 'BAR_LIMIT'),)
        small_end = start + timedelta(minutes=1, milliseconds=1)
        limit = 60000
        bars = source.query('SSE.510300', 'm1', start, small_end, as_of=end).bars
        self.assertEqual([bar.time.minute for bar in bars], [31, 32])

    def test_no_partial_success_if_second_segment_fails_or_cutoff_changes(self):
        error = grpc.RpcError()
        error.code = lambda: grpc.StatusCode.UNIMPLEMENTED
        codes = ['SSE.%06d' % (600000+i) for i in range(17)]
        start = datetime(2024, 1, 1, tzinfo=SH)
        end = datetime(2024, 1, 2, tzinfo=SH)
        cutoff = milliseconds(end) - 150
        calls = []

        def reply(req, timeout, metadata):
            calls.append(req.as_of_ms)
            if len(req.instruments) == 1 and failure == 'rpc':
                raise error
            current = cutoff + int(len(req.instruments) == 1 and failure == 'changed')
            trailers = metadata + (('x-qmt-as-of-ms', str(current)),)
            if failure == 'missing':
                trailers = ()
            response = h.QueryBarsBatchResponse(results=[dict(instrument=i) for i in req.instruments])
            return response, SimpleNamespace(trailing_metadata=lambda: trailers)

        history = SimpleNamespace(QueryBarsBatch=SimpleNamespace(with_call=reply))
        source = HistorySource(SimpleNamespace(history=history, timeout=5))
        for failure in ('rpc', 'changed', 'missing'):
            calls.clear()
            with self.subTest(failure=failure), self.assertRaises(
                    grpc.RpcError if failure == 'rpc' else HistoryProtocolError):
                source.query_batch(codes, 'd1', start, end, as_of=end)
            self.assertEqual(calls, [milliseconds(end)] + ([] if failure == 'missing' else [cutoff]))

    def test_download_once_and_require_matching_protocol(self):
        from proxy.server import create_server
        calls = Fixture()
        cfg = dict(workers=1,page_size=1,page_ttl_seconds=2,max_page_tokens=3,source_id='test',rpc_timeout_seconds=5)
        cfg['channel'] = {'profile': {'operations': ['QueryBars']}}
        service = Services(calls,cfg)
        principal = dict(client_id='fixture')
        service.principal = lambda ctx: principal
        server = create_server(cfg)
        g.add_HistoryServiceServicer_to_server(service,server)
        port = server.add_insecure_port('127.0.0.1:0')
        server.start()
        try:
            with grpc.insecure_channel('127.0.0.1:'+str(port)) as channel:
                stub = g.HistoryServiceStub(channel)
                req = h.QueryBarsRequest(period=h.BAR_PERIOD_DAY,adjustment=h.ADJUSTMENT_RAW)
                req.instrument.stock_code = '510300.SH'
                req.range.start_ms, req.range.end_ms = 1704211200000, 1704384000000
                with self.assertRaises(grpc.RpcError) as mismatch:
                    stub.QueryBars(req, timeout=2)
                self.assertEqual(mismatch.exception.code(), grpc.StatusCode.FAILED_PRECONDITION)
                self.assertEqual(calls.downloads, 0)
                reply, call = stub.QueryBars.with_call(req, timeout=2, metadata=BAR_METADATA)
                self.assertIn(BAR_METADATA[0], call.trailing_metadata())
                self.assertEqual([(b.time, b.volume) for b in reply.bars], [(1704240000,500), (1704326400,500)])
                self.assertEqual(calls.downloads, 1)
                sdk = SimpleNamespace(history=stub, timeout=2)
                result = HistorySource(sdk).query('SSE.510300', 'd1', datetime(2024, 1, 3, tzinfo=SH),
                                                  datetime(2024, 1, 5, tzinfo=SH))
                self.assertEqual([int(bar.time.timestamp()) for bar in result.bars], [1704240000, 1704326400])
                self.assertTrue(all(k['subscribe'] is False and k['fill_data'] is False for k in calls.calls))
        finally:
            server.stop(0).wait()

if __name__ == '__main__':
    unittest.main()
