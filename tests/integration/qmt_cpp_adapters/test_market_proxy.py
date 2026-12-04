"""行情订阅身份、源句柄共享、断开回收和空闲心跳。"""
from contextlib import nullcontext
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from uuid import uuid4
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT/'src/QmtAdapters'), str(ROOT/'connectors/qmt_shm/agent')]
from proxy.generate import generate
generated = tempfile.TemporaryDirectory()
assert generate(Path(generated.name)) == 0
sys.path.insert(0, generated.name)
from proxy.market import MarketServices
from proxy.services import Services
from qmt.proxy.v1 import market_pb2 as pb
from shm.channel import SourceError, SourceQueueFull


class Context:
    def __init__(self):
        self.client = str(uuid4())

    def time_remaining(self):
        return 2

    def is_active(self):
        return True

    def abort(self, code, message):
        raise SourceError(code.name)


class Fake:
    generation = 1

    def __init__(self):
        self.sets = []
        self.updates = []

    def call(self, op, args, deadline):
        if op == 'SetSymbols':
            self.sets.append(args['codes'])
            return {}
        if op == 'GetSnapshot':
            return dict(ticks=[], unavailable=[dict(stock_code=c) for c in args['codes']])
        if op == 'PollQuotes':
            result, self.updates = self.updates, []
            return dict(ticks=result)
        raise AssertionError(op)


class Proxy(MarketServices, Services):
    def principal(self, ctx):
        return dict(client_id=ctx.client)


class Markets(unittest.TestCase):
    def test_retired_ids_survive_restart_and_late_creation(self):
        cfg = dict(max_page_tokens=2,page_ttl_seconds=1,workers=2,rpc_timeout_seconds=2,
                   reconnect_grace=.01,heartbeat_seconds=1,quote_poll_seconds=10,
                   quote_poll_count=2,quote_retention_batches=2)
        ctx = Context()
        req = pb.SetSubscriptionRequest(instruments=[{'stock_code':'510300.SH'}])
        req.subscription.client_id, req.subscription.revision = ctx.client, 1
        with tempfile.TemporaryDirectory() as directory:
            old = Proxy(Fake(),cfg)
            old.pair_directory = directory
            old.init_market()
            ids = [str(uuid4()) for _ in range(256)]
            try:
                for ident in ids:
                    req.subscription.subscription_id = ident
                    old.CloseSubscription(req.subscription,ctx)
                self.assertFalse(old.subscriptions)
            finally:
                old.close_market()
            new = Proxy(Fake(),cfg)
            new.pair_directory = directory
            new.init_market()
            try:
                req.subscription.subscription_id = ids[0]
                new.CloseSubscription(req.subscription,ctx)
                with self.assertRaisesRegex(SourceError,'FAILED_PRECONDITION'):
                    new.SetSubscription(req,ctx)
                self.assertFalse(new.channel.sets)
            finally:
                new.close_market()

    def test_cancel_releases_idle_watch_before_heartbeat(self):
        class Cancellable(Context):
            active = True
            def add_callback(self, callback):
                self.cancel_callback = callback
                return True
            def is_active(self):
                return self.active
        ctx = Cancellable()
        proxy = Proxy(Fake(),dict(max_page_tokens=2,page_ttl_seconds=1,workers=2,rpc_timeout_seconds=2,
                    reconnect_grace=120,heartbeat_seconds=120,quote_poll_seconds=120,
                    quote_poll_count=2,quote_retention_batches=2))
        proxy.init_market()
        self.addCleanup(proxy.close_market)
        req = pb.SetSubscriptionRequest(instruments=[{'stock_code':'510300.SH'}])
        req.subscription.client_id,req.subscription.subscription_id,req.subscription.revision = ctx.client,str(uuid4()),1
        handle = proxy.SetSubscription(req,ctx)
        stream = proxy.WatchTicks(pb.WatchTicksRequest(subscription=handle),ctx)
        self.assertTrue(next(stream).batch.snapshot_complete)
        thread = threading.Thread(target=lambda: next(stream,None))
        thread.start()
        ctx.active = False
        ctx.cancel_callback()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(next(iter(proxy.subscriptions.values())).watchers,0)

    def test_idle_poll_wakes_on_new_revisions_and_ignores_stream_notifications(self):
        polls = queue.Queue()
        class Idle(Fake):
            def call(self, op, args, deadline):
                if op == 'PollQuotes':
                    polls.put(self.sets[-1])
                return super().call(op, args, deadline)

        proxy = Proxy(Idle(), dict(max_page_tokens=5,page_ttl_seconds=10,workers=2,rpc_timeout_seconds=2,
                                   reconnect_grace=120,heartbeat_seconds=5,quote_poll_seconds=60,
                                   quote_poll_count=128,quote_retention_batches=2))
        proxy.init_market()
        self.addCleanup(proxy.close_market)
        ctx = Context()
        req = pb.SetSubscriptionRequest(instruments=[{'stock_code':'510300.SH'}])
        req.subscription.client_id, req.subscription.subscription_id, req.subscription.revision = ctx.client,str(uuid4()),1
        proxy.SetSubscription(req,ctx)
        self.assertEqual(polls.get(timeout=2), ['510300.SH'])
        proxy.SetSubscription(req,ctx)
        self.assertEqual(proxy.poll_revision,1)
        req.subscription.revision = 2
        req.instruments.add(stock_code='510500.SH')
        proxy.SetSubscription(req,ctx)
        self.assertEqual(polls.get(timeout=2), ['510300.SH','510500.SH'])
        with proxy.lock:
            self.assertEqual(proxy.poll_revision,2)
            # 维护线程在未来重查条件；同一轮普通流通知不能启动另一次源轮询。
            def consumer_notification(predicate, timeout):
                proxy.lock.notify_all()
                self.assertFalse(predicate())
            with patch.object(proxy.lock, 'wait_for', side_effect=consumer_notification):
                self.assertTrue(proxy._wait_for_poll(time.monotonic()+60, 2))

    def test_malformed_source_does_not_publish_and_recovers_next_generation(self):
        code = '510300.SH'
        valid = dict(instrument=dict(stock_code=code), time_ms=100, volume=42)
        source = Fake()
        proxy = Proxy(source, dict(max_page_tokens=5,page_ttl_seconds=10,workers=2,rpc_timeout_seconds=2,
                                   reconnect_grace=10,heartbeat_seconds=1,quote_poll_seconds=60,
                                   quote_poll_count=4,quote_retention_batches=2))
        proxy.init_market()
        self.addCleanup(proxy.close_market)
        # 此例手动控制每轮源故障与恢复；停下后台线程后再建立订阅。
        proxy.stop_market.set()
        proxy._wake_market_readers()
        proxy.quote_thread.join()
        proxy.stop_market.clear()
        ctx = Context()
        req = pb.SetSubscriptionRequest(instruments=[{'stock_code':code}])
        req.subscription.client_id, req.subscription.subscription_id, req.subscription.revision = ctx.client,str(uuid4()),1
        handle = proxy.SetSubscription(req,ctx)
        state, = proxy.subscriptions.values()
        original = state.generation
        for invalid in ([valid, {}], [dict(valid, time_ms=0)], [dict(valid, volume='bad')], None, {}):
            with self.subTest(invalid=invalid), patch.object(source,'call',return_value={'ticks':invalid}):
                with self.assertRaisesRegex(SourceError,'DATA_LOSS'):
                    proxy.poll_quotes()
                self.assertEqual((state.sequence, list(state.log)), (0, []))
        # 旧单帧端缺字段也通过维护线程的恢复分支。下一轮来自多帧端，正常批次应可续读。
        poll = proxy.poll_quotes
        def source_round():
            if state.generation == original:
                with patch.object(source,'call',return_value={}):
                    return poll()
            with patch.object(source,'quote_batches',create=True,return_value=iter([[valid]])):
                return poll()
        with patch.object(proxy,'poll_quotes',side_effect=source_round), patch.object(
                proxy,'_wait_for_poll', side_effect=[True,True,False]), patch.object(
                proxy,'stop_market', Mock(is_set=lambda:False)):
            proxy.maintain_market()
        self.assertNotEqual(state.generation, original)
        self.assertEqual(state.sequence, 1)
        def replay(generation):
            return proxy.WatchTicks(pb.WatchTicksRequest(subscription=handle,after_cursor=generation+b'\x00'*8),ctx)
        with self.assertRaisesRegex(SourceError,'OUT_OF_RANGE'):
            next(replay(original))
        stream = replay(state.generation)
        self.addCleanup(stream.close)
        tick, = next(stream).batch.ticks
        self.assertEqual((tick.instrument.stock_code, tick.time_ms, tick.volume), (code,100,42))

    def test_poll_deadlines_saturated_drain_and_queue_pressure(self):
        # 使用虚拟单调钟逐轮量出起始时刻，避免把 CI 调度抖动计入源耗时。
        proxy = MarketServices()
        proxy.cfg = dict(quote_poll_seconds=1)
        proxy.source_lock = nullcontext()
        proxy.poll_revision = 0
        proxy.applied = (1, {'510300.SH'})
        proxy.invalidate = Mock()
        clock = [0.]
        starts = []
        # 初始空闲、满批追读、部分活跃、三次空读、慢源、本机拥塞、源游标缺口。
        observations = iter([(0.4,(False,False)),(.2,(True,True)),(.02,(True,False)),
                             (.01,(False,False)),(.01,(False,False)),(.01,(False,False)),
                             (1.5,(False,False)),(.1,SourceQueueFull()),(.1,SourceError('OUT_OF_RANGE'))])

        def wait(deadline, revision):
            clock[0] = max(clock[0], deadline)
            return len(starts) < 9

        def poll():
            starts.append(clock[0])
            elapsed, outcome = next(observations)
            if len(starts) == 9:
                self.assertEqual(proxy.applied, (1, {'510300.SH'}))
                proxy.invalidate.assert_not_called()
            clock[0] += elapsed
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        proxy.stop_market = threading.Event()
        proxy._wait_for_poll = wait
        proxy.poll_quotes = poll
        with patch('proxy.market.time.monotonic', side_effect=lambda: clock[0]):
            proxy.maintain_market()
        for actual, expected in zip(starts, [1.,2.,2.2,2.325,2.575,3.075,4.075,5.575,6.675]):
            self.assertAlmostEqual(actual, expected)
        proxy.invalidate.assert_called_once()
        self.assertIsNone(proxy.applied)

    def test_saturated_poll_yields_to_waiting_subscription_close(self):
        first_poll, release_poll = threading.Event(), threading.Event()

        class Saturated(Fake):
            polls = 0

            def call(self, op, args, deadline):
                if op == 'PollQuotes':
                    self.polls += 1
                    first_poll.set()
                    if not release_poll.wait(2):
                        raise AssertionError('poll was not released')
                    return dict(ticks=[dict(instrument=dict(stock_code='510300.SH'),time_ms=self.polls)])
                return super().call(op,args,deadline)

        source = Saturated()
        proxy = Proxy(source,dict(max_page_tokens=5,page_ttl_seconds=10,workers=2,rpc_timeout_seconds=2,
                                  reconnect_grace=10,heartbeat_seconds=1,quote_poll_seconds=60,
                                  quote_poll_count=1,quote_retention_batches=2))
        proxy.init_market()
        self.addCleanup(proxy.close_market)
        self.addCleanup(release_poll.set)
        ctx = Context()
        request = pb.SetSubscriptionRequest()
        request.subscription.client_id = ctx.client
        request.subscription.subscription_id = str(uuid4())
        request.subscription.revision = 1
        request.instruments.add(stock_code='510300.SH')
        handle = proxy.SetSubscription(request,ctx)
        self.assertTrue(first_poll.wait(2))
        closed = []
        closer = threading.Thread(target=lambda: closed.append(proxy.CloseSubscription(handle,ctx)))
        closer.start()
        try:
            until = time.monotonic() + 2
            while time.monotonic() < until:
                with proxy.source_lock.condition:
                    if len(proxy.source_lock.waiters) == 2:
                        break
                time.sleep(.001)
            else:
                self.fail('close did not queue behind the in-flight poll')
        finally:
            release_poll.set()
            closer.join(2)
        self.assertEqual(len(closed),1)
        self.assertEqual(source.polls,1)
        self.assertEqual(source.sets,[['510300.SH'],[]])

    def test_isolation_lease_and_cursor(self):
        source = Fake()
        proxy = Proxy(source,dict(max_page_tokens=5,page_ttl_seconds=10,workers=2,rpc_timeout_seconds=2,
                                  reconnect_grace=.15, heartbeat_seconds=.025,quote_poll_seconds=.005,
                                  quote_poll_count=5,quote_retention_batches=2))
        proxy.init_market()
        self.addCleanup(proxy.close_market)
        a,b = Context(), Context()
        def add(ctx):
            req = pb.SetSubscriptionRequest()
            req.subscription.subscription_id,req.subscription.client_id = str(uuid4()),ctx.client
            req.subscription.revision = 1
            req.instruments.add(stock_code='510300.SH')
            return proxy.SetSubscription(req,ctx)
        ha,hb = add(a),add(b)
        self.assertEqual(source.sets, [['510300.SH']])
        stream = proxy.WatchTicks(pb.WatchTicksRequest(subscription=hb),b)
        self.addCleanup(stream.close)
        baseline = next(stream).batch
        self.assertTrue(baseline.snapshot_complete)
        self.assertEqual(next(stream).WhichOneof('payload'), 'heartbeat')
        with self.assertRaisesRegex(SourceError,'PERMISSION_DENIED'):
            proxy.CloseSubscription(hb,a)
        proxy.CloseSubscription(ha,a)
        self.assertEqual(source.sets, [['510300.SH']])
        source.updates = [dict(instrument=dict(stock_code='510300.SH'),time_ms=123)]
        until = time.monotonic()+2
        for frame in stream:
            self.assertLess(time.monotonic(),until)
            if frame.HasField('batch'):
                self.assertEqual(frame.batch.ticks[0].time_ms,123)
                break
        stream.close()
        replay = proxy.WatchTicks(pb.WatchTicksRequest(subscription=hb,after_cursor=baseline.cursor),b)
        self.assertEqual(next(replay).batch.ticks[0].time_ms,123)
        replay.close()
        until = time.monotonic()+2
        while source.sets[-1] and time.monotonic() < until:
            time.sleep(.01)
        self.assertEqual(source.sets, [['510300.SH'], []])


if __name__ == '__main__':
    unittest.main()
