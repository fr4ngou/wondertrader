"""真实 SDK/gRPC 编解码、原七字段 QMT Frame、闭合窗口和补数回读。"""
import importlib.util
import queue
import sys
import threading
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import grpc

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT/'src/QmtAdapters'), str(ROOT/'connectors/qmt_shm/agent')]
from proxy.generate import generate

generated = tempfile.TemporaryDirectory()
assert generate(Path(generated.name)) == 0
sys.path.insert(0,generated.name)
from proxy.collection_profile import HISTORY_BUSY
from proxy.services import SH, Services
from shm.channel import Channel, SourceError, SourceQueueFull
from unittest.mock import Mock, patch
from qmt.proxy.v1 import history_pb2 as h, history_pb2_grpc as g
from agent.market import Source

class Frame:
    columns = ('time','open','high','low','close','volume','amount')
    def __init__(self, rows):
        self.rows = rows
    def __len__(self):
        return len(self.rows)
    def itertuples(self, **kwargs):
        return iter(self.rows)

class Fixture:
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
        service.history = Mock(return_value=h.BarPage())
        service._batch_bars = Mock(return_value={code: []})
        fields = dict(period=h.BAR_PERIOD_DAY, adjustment=h.ADJUSTMENT_RAW)
        bounds = dict(start_ms=1790697600000, end_ms=1790784000000)
        single = h.QueryBarsRequest(query=dict(instrument=dict(stock_code=code), range=bounds), **fields)
        batch = h.QueryBarsBatchRequest(instruments=[dict(stock_code=code)], range=bounds, **fields)
        context, principal = Mock(time_remaining=lambda: 5), {'client_id': 'fixture'}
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

    def test_batch_history_lock_is_collection_only(self):
        cfg = dict(workers=1, page_size=512, page_ttl_seconds=2, max_page_tokens=3, source_id='test', rpc_timeout_seconds=5,
                   channel={'profile': {'operations': ['QueryBars']}})
        service = Services(Fixture(), cfg)
        service.trading_days = Mock(return_value={'days': []})
        service._batch_bars = Mock(return_value={'510300.SH': []})
        req = h.QueryBarsBatchRequest(instruments=[{'stock_code': '510300.SH'}], period=h.BAR_PERIOD_DAY,
                                      adjustment=h.ADJUSTMENT_RAW,
                                      range={'start_ms': 1704211200000, 'end_ms': 1704384000000})
        context = Mock(time_remaining=lambda: 5)
        context.abort.side_effect = RuntimeError('RPC aborted')
        call = lambda: Services.QueryBarsBatch.__wrapped__(service, req, context, {'client_id': 'fixture'})
        with service.collection_history:
            self.assertEqual(call().results[0].instrument.stock_code, '510300.SH')
            service.collection_symbols = {'510300.SH'}
            with self.assertRaisesRegex(RuntimeError, 'RPC aborted'):
                call()
            self.assertTrue(service.collection_history.locked())
            context.abort.assert_called_once_with(grpc.StatusCode.RESOURCE_EXHAUSTED, HISTORY_BUSY)
        self.assertEqual(service._batch_bars.call_count, 1)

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

    def test_download_once_and_read_frozen_pages(self):
        calls = Fixture()
        cfg = dict(workers=1,page_size=1,page_ttl_seconds=2,max_page_tokens=3,source_id='test',rpc_timeout_seconds=5)
        cfg['channel'] = {'profile': {'operations': ['QueryBars']}}
        service = Services(calls,cfg)
        principal = dict(client_id='fixture')
        service.principal = lambda ctx: principal
        server = grpc.server(ThreadPoolExecutor(max_workers=2))
        g.add_HistoryServiceServicer_to_server(service,server)
        port = server.add_insecure_port('127.0.0.1:0')
        server.start()
        try:
            with grpc.insecure_channel('127.0.0.1:'+str(port)) as channel:
                stub = g.HistoryServiceStub(channel)
                req = h.QueryBarsRequest(period=h.BAR_PERIOD_DAY,adjustment=h.ADJUSTMENT_RAW)
                req.query.instrument.stock_code = '510300.SH'
                req.query.range.start_ms, req.query.range.end_ms = 1704211200000, 1704384000000
                first = stub.QueryBars(req, timeout=2)
                self.assertEqual((calls.downloads,len(first.bars),first.bars[0].time,first.bars[0].volume),(1,1,1704240000,500))
                req.query.page_token = first.info.next_page_token
                req.MergeFromString(bytes((4 << 3, 1)))  # 旧调用方的补数标记不影响续页。
                calls.rows.clear()
                second = stub.QueryBars(req,timeout=2)
                self.assertEqual((second.bars[0].time,second.info.source_version),(1704326400,first.info.source_version))
                self.assertFalse(second.info.next_page_token)
                self.assertEqual(calls.downloads, 1)
                self.assertTrue(all(k['subscribe'] is False and k['fill_data'] is False for k in calls.calls))
        finally:
            server.stop(0).wait()

if __name__ == '__main__':
    unittest.main()
