"""回报采集的 SQLite 提交、订阅者通知、停止及游标重放，无柜台写操作。"""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from test_trades import Context, Harness, reports


class CancellableContext(Context):
    def __init__(self):
        self.active = True

    def add_callback(self, callback):
        self.callback = callback
        return True

    def is_active(self):
        return self.active

    def cancel(self):
        self.active = False
        self.callback()


class TradeStreamTest(unittest.TestCase):
    def test_existing_stream_rechecks_binding_even_between_buffered_events(self):
        self.event('first')
        self.event('second')
        self.svc._pump_once()
        stream = self.svc.WatchTradeReports(self.req, Context())
        self.assertEqual(next(stream).event.rejection.reason_code,'first')
        self.svc.client = dict(bindings=[],client_id='reader')
        with self.assertRaisesRegex(Exception,'PERMISSION_DENIED'):
            next(stream)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = temp.name
        self.cfg = dict(workers=1, heartbeat_seconds=30, rpc_timeout_seconds=60, max_page_tokens=4,
                        page_ttl_seconds=60, source_id='fixture', channel={'profile': {
                            'operations': [], 'trade_binding': {'binding_id': 'fixture'}}})
        self.items = []
        self.requests = []
        self.svc = Harness(self, self.cfg)
        self.svc.client = dict(bindings=['fixture'], client_id='reader')
        self.svc.init_trades(self.path)
        self.addCleanup(self.svc.close_trades)
        # 由测试单步推进源，在可重复的精确时序下核对提交和唤醒。
        self.cfg['channel']['profile']['operations'].append('PollTradeReports')
        self.req = reports.WatchTradeReportsRequest(binding_id='fixture', initial=1)

    def call(self, op, args, deadline):
        self.assertEqual(op, 'PollTradeReports')
        self.requests.append((args['epoch'], args['after']))
        return dict(epoch='e1', first=1, last=len(self.items),
                    items=[(i, row) for i,row in enumerate(self.items, 1) if i > args['after']][:args['count']])

    def event(self, reason):
        self.items.append(dict(trading_day=20240108, rejection=dict(operation=1, reason_code=reason)))

    def test_idle_refresh_without_checkpoint_write_and_resume_after_restart(self):
        self.svc._pump_once()
        writes = self.svc.trade_db.total_changes
        self.svc.trade_observed = None
        self.svc._pump_once()
        self.assertEqual(self.svc.trade_db.total_changes, writes)
        self.assertTrue(self.svc._reports_ready())
        idle = self.svc.WatchTradeReports(self.req, Context())
        self.assertTrue(next(idle).HasField('heartbeat'))
        self.assertEqual(self.svc.activity.snapshot()['clients']['reader']['active_streams'],1)
        self.assertNotIn('WatchTradeReports',self.svc.activity.snapshot()['last_success_ms'])
        idle.close()
        self.assertEqual(self.svc.activity.snapshot()['clients']['reader']['active_streams'],0)
        self.event('first')
        self.svc._pump_once()
        stream = self.svc.WatchTradeReports(self.req, Context())
        cursor = next(stream).event.cursor
        self.assertIn('WatchTradeReports',self.svc.activity.snapshot()['last_success_ms'])
        stream.close()
        self.event('second')
        self.svc._pump_once()
        self.svc.close_trades()
        self.cfg['channel']['profile']['operations'].clear()
        self.svc.init_trades(self.path)
        self.cfg['channel']['profile']['operations'].append('PollTradeReports')
        self.svc._pump_once()
        self.assertEqual(self.requests[-1], ('e1',2))
        self.req.after_cursor = cursor
        self.assertEqual(next(self.svc.WatchTradeReports(self.req, Context())).event.rejection.reason_code,'second')

    def test_event_insert_and_cached_checkpoint_rollback_together(self):
        self.svc._pump_once()
        self.event('retry')
        self.svc.trade_db.execute("CREATE TRIGGER fail_checkpoint BEFORE INSERT ON checkpoints "
                                  "BEGIN SELECT RAISE(ABORT, 'injected'); END")
        with self.assertRaisesRegex(sqlite3.IntegrityError, 'injected'):
            self.svc._pump_once()
        self.assertEqual(self.svc.trade_checkpoint, ('e1',0))
        self.assertEqual(self.svc.trade_db.execute('SELECT count(*) FROM events').fetchone()[0],0)
        self.svc.trade_db.execute('DROP TRIGGER fail_checkpoint')
        self.svc._pump_once()
        self.assertEqual(self.requests[-2:], [('e1',0),('e1',0)])
        self.assertEqual(next(self.svc.WatchTradeReports(self.req, Context())).event.rejection.reason_code,'retry')

    def test_waiting_and_suspended_readers_see_same_commit_before_heartbeat(self):
        self.svc._pump_once()
        streams = [self.svc.WatchTradeReports(self.req, Context()) for _ in range(3)]
        for stream in streams:
            self.assertTrue(next(stream).HasField('heartbeat'))
        ready = threading.Event()
        waiting = []
        wait = self.svc.trade_updates.wait

        def observed_wait(timeout):
            waiting.append(threading.current_thread())
            if len(set(waiting)) == 2:
                ready.set()
            return wait(timeout)

        with patch.object(self.svc.trade_updates, 'wait', observed_wait), ThreadPoolExecutor(2) as workers:
            readers = [workers.submit(next, stream) for stream in streams[:2]]
            try:
                self.assertTrue(ready.wait(2))
                self.event('new_order_report')
                self.svc._pump_once()
                frames = [job.result(timeout=2) for job in readers] + [next(streams[2])]
                cursors = {frame.event.cursor for frame in frames if frame.event.rejection.reason_code=='new_order_report'}
                self.assertEqual(len(cursors),1)
                self.assertTrue(all(frame.event.cursor in cursors for frame in frames))
            finally:
                self.svc.close_trades()

    def test_reader_waits_for_next_source_page_without_ready_heartbeat(self):
        self.svc._pump_once()
        for index in range(65):
            self.event(str(index))
        self.assertTrue(self.svc._pump_once())
        self.assertFalse(self.svc._reports_ready())
        stream = self.svc.WatchTradeReports(self.req, Context())
        self.assertEqual([next(stream).event.rejection.reason_code for _ in range(64)], list(map(str, range(64))))
        waiting = threading.Event()
        wait = self.svc.trade_updates.wait

        def observed_wait(timeout):
            waiting.set()
            return wait(timeout)

        with patch.object(self.svc.trade_updates, 'wait', observed_wait), ThreadPoolExecutor(1) as worker:
            reading = worker.submit(next, stream)
            try:
                self.assertTrue(waiting.wait(2))
                self.assertFalse(self.svc._pump_once())
                self.assertEqual(reading.result(timeout=2).event.rejection.reason_code, '64')
                self.assertTrue(next(stream).HasField('heartbeat'))
            finally:
                self.svc.close_trades()

    def test_cancel_and_shutdown_interrupt_wait_without_heartbeat(self):
        self.svc._pump_once()
        for shutdown in (False, True):
            ctx = CancellableContext()
            stream = self.svc.WatchTradeReports(self.req, ctx)
            self.assertTrue(next(stream).HasField('heartbeat'))
            ready = threading.Event()
            wait = self.svc.trade_updates.wait

            def observed_wait(timeout):
                ready.set()
                return wait(timeout)

            with patch.object(self.svc.trade_updates, 'wait', observed_wait), ThreadPoolExecutor(1) as worker:
                stopped = worker.submit(next, stream, None)
                try:
                    self.assertTrue(ready.wait(2))
                    if shutdown:
                        self.svc.close_trades()
                    else:
                        ctx.cancel()
                    self.assertIsNone(stopped.result(timeout=2))
                finally:
                    ctx.cancel()

    def test_collection_interval_keeps_old_pairs_and_overrides_quote_interval(self):
        self.assertEqual(self.svc.trade_poll_seconds,.25)
        self.cfg['channel']['profile']['operations'].clear()
        self.cfg['quote_poll_seconds'] = .37
        self.svc.close_trades()
        self.svc.init_trades(self.path)
        self.assertEqual(self.svc.trade_poll_seconds,.37)
        self.cfg['trade_report_poll_seconds'] = .15
        self.svc.close_trades()
        self.svc.init_trades(self.path)
        self.assertEqual(self.svc.trade_poll_seconds,.15)

    def test_no_reader_active_tail_empty_backoff_and_failure(self):
        delays = []
        checkpoints = []
        source_call = self.call

        def read(op, args, until):
            if len(delays) == 5:
                raise OSError('synthetic source offline')
            return source_call(op,args,until)

        def wait(delay):
            delays.append(delay)
            checkpoints.append(self.svc.trade_checkpoint)
            if len(delays) == 1:
                for i in range(65):
                    self.event(str(i))
            if len(delays) == 6:
                self.svc.trade_stop.set()

        maximum = self.svc.trade_poll_seconds
        with patch.object(self, 'call', read), patch.object(self.svc.trade_poll_wake, 'wait', wait):
            self.svc._collect()
        self.assertEqual(delays, [maximum, maximum/8, maximum/4, maximum/2, maximum, maximum])
        self.assertEqual(self.requests[:3], [('',0), ('e1',0), ('e1',64)])
        self.assertEqual(checkpoints, [('e1',0)]+[('e1',65)]*5)
        self.assertFalse(self.svc._reports_ready())
        self.assertEqual(self.svc.trade_db.execute('SELECT COUNT(*) FROM events').fetchone()[0],65)

    def test_slow_config_reserves_freshness_budget_and_dispatch_during_poll_is_not_lost(self):
        self.svc.close_trades()
        self.cfg['channel']['profile']['operations'].clear()
        self.cfg.update(rpc_timeout_seconds=4, trade_report_poll_seconds=30)
        self.svc.init_trades(self.path)
        self.assertEqual(self.svc.trade_cadence.maximum, 2)
        source_call = self.call
        wakes = []

        def during_read(op, args, until):
            if not wakes:
                self.svc.trade_poll_wake.set()
            return source_call(op,args,until)

        def wait(delay):
            wakes.append((delay,self.svc.trade_poll_wake.is_set()))
            if len(wakes) == 2:
                self.svc.trade_stop.set()

        with patch.object(self, 'call', during_read), patch.object(self.svc.trade_poll_wake, 'wait', wait):
            self.svc._collect()
        self.assertEqual(wakes, [(2,True), (2,False)])
