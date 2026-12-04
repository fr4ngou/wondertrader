"""用真实 Channel 和冻结入口验证只读窗口的顺序、期限、背压和旧配对。"""
from collections import deque
from concurrent.futures import Future
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'src/QmtAdapters'), str(ROOT / 'connectors/qmt_shm/agent')]
from guanheng_qmt_shm_agent.builtin_shm import PendingIO
from shm.channel import Channel, SourceError, _RequestQueue


class SourceFault(Exception):
    pass


class Terminal:
    def __init__(self):
        self.calls = []

    def call(self, op, args):
        self.calls.append((op, args))
        if args.get('fail'):
            raise SourceFault('NOT_FOUND')
        return args

    def reset_quotes(self):
        pass


class Link:
    def __init__(self):
        self.inbox, self.outbox = deque(), deque()
        self.closed = self.full = False

    def poll(self, credit):
        pass

    def receive(self, credit):
        if not self.inbox:
            raise PendingIO()
        packet = self.inbox.popleft()
        credit.require()
        credit.used(packet)
        return packet

    def send(self, packet, credit):
        if self.full:
            raise PendingIO()
        credit.require()
        credit.used(packet)
        self.outbox.append(packet)

    def close(self):
        self.closed = True


class ReadWindowTest(unittest.TestCase):
    def setUp(self):
        self.channel = Channel.__new__(Channel)
        self.settings = dict(max_frame=2097152, io_seconds=2, reconnect_seconds=1, profile={},
                             transport=dict(schema_version='qmt.builtin-shm.v2', agent_slots=8))
        self.channel.settings = self.settings
        self.channel.pending = _RequestQueue(32)
        self.channel.stop = threading.Event()
        self.link = Link()
        self.terminal = Terminal()
        self.ns = dict(_settings=self.settings, SourceFault=SourceFault)
        entry = ROOT / 'src/QmtAdapters/agent/entry.py'
        exec(compile(entry.read_bytes(), str(entry), 'exec'), self.ns)
        self.ns.update(_link=self.link, _closed=False, _native=self.terminal)
        self.sent = []

    def enqueue(self, op, **args):
        future = Future()
        self.channel.pending.put((op, args, time.monotonic()+2, future))
        return future

    def send(self, packet, until):
        self.link.inbox.append(packet)
        self.sent.append(packet)

    def receive(self, until):
        if not self.link.outbox:
            self.ns['agent_tick'](None)
        return self.link.outbox.popleft()

    def test_delivery_order_source_failure_and_barriers(self):
        first = self.enqueue('GetAccount', item=1)
        bad = self.enqueue('GetInstrument', fail=True)
        third = self.enqueue('GetAccount', item=3)
        barrier = self.enqueue('CancelOrder', expires_ms=int((time.time()+1)*1000))
        later = self.enqueue('GetInstrument', item=4)
        self.channel._exchange(self)
        self.assertEqual(first.result(), {'item':1})
        self.assertEqual(bad.exception().code, 'NOT_FOUND')
        self.assertEqual(third.result(), {'item':3})
        self.assertFalse(barrier.done())
        self.assertFalse(later.done())
        self.channel._exchange(self)
        self.channel._exchange(self)
        self.assertEqual([p['op'] for p in self.sent], ['ReadWindow','CancelOrder','GetInstrument'])
        self.assertTrue(barrier.done())
        self.assertEqual(later.result(), {'item':4})

    def test_v1_and_window_frame_fallback(self):
        for slots, frame in ((1, 2097152), (8, 1100)):
            with self.subTest(slots=slots):
                self.settings['transport'] = dict(schema_version='qmt.builtin-shm.v1') if slots == 1 else dict(
                    schema_version='qmt.builtin-shm.v2', agent_slots=slots)
                self.settings['max_frame'] = frame
                a, b = self.enqueue('GetAccount', item=1), self.enqueue('GetAccount', item=2)
                self.channel._exchange(self)
                if slots == 1:
                    self.assertFalse(b.done())
                    self.channel._exchange(self)
                self.assertEqual([a.result(), b.result()], [{'item':1}, {'item':2}])
                self.assertEqual([p['op'] for p in self.sent], ['GetAccount','GetAccount'])
                self.sent.clear()

    def packet(self, items):
        end = int((time.time()+1)*1000)
        return dict(v=1,id='window',op='ReadWindow',expires_ms=end,args=dict(requests=[
            dict(v=1,id=str(i),op=op,args=dict(item=i),expires_ms=end) for i, op in enumerate(items)]))

    def test_source_credit_full_ring_and_expired_child(self):
        packet = self.packet(['GetAccount']*7)
        packet['args']['requests'][2]['expires_ms'] = 0
        self.link.inbox.append(packet)
        self.link.full = True
        self.ns['agent_tick'](None)
        self.ns['agent_tick'](None)
        self.assertEqual(len(self.terminal.calls), 1)
        self.link.full = False
        self.ns['agent_tick'](None)
        self.assertEqual([p['id'] for p in self.link.outbox], ['0','1','2','3'])
        self.assertEqual(self.link.outbox[2]['error'],'DEADLINE_EXCEEDED')
        self.ns['agent_tick'](None)
        self.assertEqual([p['id'] for p in self.link.outbox], list('0123456'))
        self.assertEqual([arg['item'] for _,arg in self.terminal.calls],[0,1,3,4,5,6])

    def test_invalid_mixed_window_rejected_before_any_call(self):
        for modify in ('write','duplicate','over_capacity','old_pair'):
            with self.subTest(modify=modify):
                self.setUp()
                packet = self.packet(['GetAccount', 'CancelOrder' if modify=='write' else 'GetInstrument'])
                if modify=='duplicate':
                    packet['args']['requests'][1]['id'] = '0'
                if modify=='over_capacity':
                    packet = self.packet(['GetAccount']*9)
                if modify=='old_pair':
                    self.settings['transport'] = {'schema_version':'qmt.builtin-shm.v1'}
                self.link.inbox.append(packet)
                self.ns['agent_tick'](None)
                self.assertTrue(self.link.closed)
                self.assertFalse(self.terminal.calls)
                self.assertFalse(self.link.outbox)

    def test_partial_disconnect_completes_pending_and_never_resends(self):
        a, b, c = [self.enqueue('GetInstrument', item=i) for i in range(3)]
        receive = self.receive
        def interrupted(until):
            if a.done():
                raise OSError('disconnected')
            return receive(until)
        with patch.object(self, 'receive', side_effect=interrupted), self.assertRaises(OSError):
            self.channel._exchange(self)
        self.assertEqual(a.result(), {'item':0})
        self.assertEqual([b.exception().code,c.exception().code], ['UNAVAILABLE']*2)
        self.assertEqual(len(self.sent),1)

    def test_late_member_and_queue_cancel_do_not_fail_neighbors(self):
        now = time.monotonic()
        early = Future()
        self.channel.pending.put(('GetAccount', {}, now+.05, early))
        cancelled = self.enqueue('GetAccount', item=2)
        cancelled.cancel()
        last = self.enqueue('GetInstrument', item=3)
        receive = self.receive
        def late(until):
            clock.return_value = now+.06
            return receive(until)
        with patch('shm.channel.time.monotonic', return_value=now) as clock, patch.object(self, 'receive', side_effect=late):
            self.channel._exchange(self)
        self.assertEqual(early.exception().code,'DEADLINE_EXCEEDED')
        self.assertTrue(cancelled.cancelled())
        self.assertEqual(last.result(),{'item':3})
        self.assertEqual(len(self.terminal.calls),2)

    def test_foreign_reply_terminates_window(self):
        a, b = self.enqueue('GetAccount'), self.enqueue('GetInstrument')
        wrong = {'v':1, 'id':'from-another-session', 'result': {}}
        with patch.object(self, 'receive', return_value=wrong), self.assertRaisesRegex(ValueError, 'identity mismatch'):
            self.channel._exchange(self)
        self.assertEqual([a.exception().code,b.exception().code],['UNAVAILABLE']*2)

    def test_failed_unsubscribe_blocks_new_generation_until_due_and_clean(self):
        market = ROOT / 'src/QmtAdapters/agent/market.py'
        exec(compile(market.read_bytes(), str(market), 'exec'), self.ns)
        context = Mock()
        context.subscribe_whole_quote.return_value = 37
        context.unsubscribe_quote.side_effect = [RuntimeError('temporary broker failure'), None]
        native = self.ns['Source'](context, {'operations':[]}, {})
        native.subscribe({'codes':['510300.SH']})
        self.ns['_native'] = native
        self.ns['_reply'] = {'v':1,'id':'old'}
        self.ns['_pending_reads'].append({'op':'GetAccount','id':'old'})
        self.settings.update(route={}, secret_hex='00', connect_seconds=2)
        new_link = Link()
        def reconnect(*args):
            self.assertFalse(native.handles or native.quote_tokens)
            return new_link
        with patch.object(self.link, 'poll', side_effect=OSError('disconnected')), patch.dict(
                self.ns, LocalTransport=Mock(), SourceConnection=Mock(side_effect=reconnect)), patch(
                    'time.monotonic', return_value=10) as clock:
            self.ns['agent_tick'](None)
            self.assertTrue(self.link.closed)
            self.assertTrue(self.ns['_cleanup_pending'])
            self.assertIsNone(self.ns['_reply'])
            self.assertFalse(self.ns['_pending_reads'])
            self.assertEqual(native.handles, {'510300.SH':37})
            self.assertFalse(native.quote_tokens)
            clock.return_value = 10.999
            for _ in range(3):
                self.ns['agent_tick'](None)
            context.unsubscribe_quote.assert_called_once_with(37)
            self.ns['SourceConnection'].assert_not_called()
            clock.return_value = 11
            self.ns['agent_tick'](None)
            self.ns['SourceConnection'].assert_called_once()
            self.assertIs(self.ns['_link'], new_link)
            self.assertFalse(self.ns['_cleanup_pending'] or new_link.outbox)
            self.assertEqual(context.unsubscribe_quote.call_count,2)

    def test_failed_generation_cannot_forward_a_paused_write_to_next_agent(self):
        channel = self.channel
        checked, release, retiring = threading.Event(), threading.Event(), threading.Event()
        channel.lock = threading.Lock()
        channel.ready = threading.Event()
        channel.ready.set()
        deadline = time.monotonic()+2
        future = Future()
        put = channel.pending.put_nowait

        def paused(item):
            checked.set()
            if not release.wait(2):
                raise AssertionError('admission was not released')
            put(item)

        def retire():
            retiring.set()
            channel._retire_generation()

        with patch.object(channel.pending, 'put_nowait', side_effect=paused):
            writer = threading.Thread(target=channel._enqueue, args=('PlaceLimitOrder', {}, deadline, future))
            writer.start()
            self.assertTrue(checked.wait(1))
            closer = threading.Thread(target=retire)
            closer.start()
            try:
                self.assertTrue(retiring.wait(1))
                # 模拟生产者在 ready 核验与实际 put 之间被抢占。此时断线线程不能完成清理。
                self.assertTrue(channel.lock.locked())
            finally:
                release.set()
                writer.join(2)
                closer.join(2)
        self.assertFalse(writer.is_alive() or closer.is_alive())
        self.assertEqual(future.exception(timeout=1).code, 'UNAVAILABLE')
        self.assertFalse(channel.ready.is_set())
        with self.assertRaisesRegex(SourceError,'UNAVAILABLE'):
            channel._enqueue('PlaceLimitOrder', {}, deadline, Future())
        with channel.lock:
            channel.ready.set()
        new = Future()
        channel._enqueue('GetInstrument', {}, deadline, new)
        channel._exchange(self)
        self.assertEqual(new.result(), {})
        self.assertEqual([p['op'] for p in self.sent], ['GetInstrument'])
        channel.stop.set()
        with self.assertRaisesRegex(SourceError,'UNAVAILABLE'):
            channel._enqueue('CancelOrder', {}, deadline, Future())
