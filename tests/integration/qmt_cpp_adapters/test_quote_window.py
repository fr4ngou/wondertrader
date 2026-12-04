"""同代行情续帧的边界、SDK 游标粒度、缺口与慢消费者。"""
from collections import deque
from pathlib import Path
import sys
import threading
import time
import unittest
from concurrent.futures import Future
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / 'src/QmtAdapters'), str(ROOT / 'connectors/qmt_shm/agent')]
from shm.channel import Channel, SourceError, _QuotePoll, _RequestQueue
from test_read_window import Link


class CallbackLifetimeTest(unittest.TestCase):
    first = '510300.SH'
    second = '510500.SH'

    def setUp(self):
        from agent.market import Source
        self.source = Source(self, {'max_quote_events': 16, 'tick_volume_scale': 100}, {})
        self.registrations = []
        self.released = []
        self.fail_add = False
        self.fail_remove = set()

    def emit(self, handle, stamp):
        code, callback = self.registrations[handle - 1]
        row = dict(time=1704240000000+stamp, volume=1, amount=1, lastPrice=1,
                   open=1, low=1, high=1, lastClose=1)
        callback({code: row, 'NOT-A-SUBSCRIPTION': row})

    def subscribe_whole_quote(self, codes, callback):
        self.assertFalse(self.source.lock.locked())
        self.registrations.append((codes[0], callback))
        handle = len(self.registrations)
        self.emit(handle, handle)
        return 0 if self.fail_add else handle

    def unsubscribe_quote(self, handle):
        self.assertFalse(self.source.lock.locked())
        self.emit(handle, 50)
        if handle in self.fail_remove:
            raise OSError('mock native failure')
        self.released.append(handle)

    def set_symbols(self, *codes):
        self.source.subscribe({'codes': list(codes)})

    def ticks(self):
        return [(t['instrument']['stock_code'],t['time_ms'] - 1704240000000)
                for t in self.source.poll({'count':100})['ticks']]

    def test_remove_readd_and_reset_while_old_callbacks_still_exist(self):
        self.set_symbols(self.first, self.second)
        self.emit(2, 12)
        self.set_symbols(self.second)
        self.set_symbols(self.first, self.second)
        self.emit(1, 88)
        self.emit(3, 13)
        self.assertEqual(self.ticks(), [(self.second,2),(self.second,12),(self.first,3),(self.first,13)])
        self.source.reset_quotes()
        self.set_symbols(self.first)
        for handle in (1, 2, 3):
            self.emit(handle, 99)
        self.assertEqual(self.ticks(), [(self.first,4)])
        self.assertCountEqual(self.released, [1,2,3])

    def test_failed_subscribe_discards_early_callback_and_late_callbacks(self):
        self.set_symbols(self.second)
        self.fail_add = True
        with self.assertRaisesRegex(Exception,'UNAVAILABLE'):
            self.set_symbols(self.first)
        self.fail_add = False
        self.set_symbols(self.first, self.second)
        self.emit(2, 88)
        self.assertEqual(self.ticks(), [(self.second,1),(self.first,3)])

    def test_failed_unsubscribe_keeps_handle_and_suppresses_rows_until_fresh_registration(self):
        self.set_symbols(self.first, self.second)
        self.fail_remove.add(1)
        with self.assertRaisesRegex(OSError,'mock native failure'):
            self.source.reset_quotes()
        self.assertEqual(self.released, [2])
        self.assertEqual(self.source.handles, {self.first: 1})
        self.emit(1, 88)
        with self.assertRaises(OSError):
            self.set_symbols(self.first)
        self.assertFalse(self.ticks())
        self.assertEqual(len(self.registrations), 2)
        self.fail_remove.clear()
        self.set_symbols(self.first)
        self.emit(1, 89)
        self.assertEqual(self.released, [2,1])
        self.assertEqual(self.ticks(), [(self.first,3)])


class QuoteWindowTest(unittest.TestCase):
    def setUp(self):
        self.chan = Channel.__new__(Channel)
        self.chan.lock = threading.Lock()
        self.cfg = dict(transport=dict(schema_version='qmt.builtin-shm.v2', agent_slots=4),
                        io_seconds=2, max_frame=2097152, reconnect_seconds=1,
                        profile={'operations':['PollQuotes']})
        self.chan.settings = self.cfg
        self.chan.pending = _RequestQueue(32)
        self.chan.stop = threading.Event()
        self.chan.ready = threading.Event()
        self.chan.ready.set()
        self.ns = dict(_settings=self.cfg)
        for name in ('market', 'entry'):
            path = ROOT / ('src/QmtAdapters/agent/%s.py' % name)
            exec(compile(path.read_bytes(), str(path), 'exec'), self.ns)
        self.source = self.ns['Source'](None, self.cfg['profile'], {})
        self.link = Link()
        self.ns.update(_link=self.link, _closed=False, _native=self.source)
        self.sent = []
        self.until = time.monotonic()+2

    def send(self, packet, until):
        self.sent.append(packet)
        self.link.inbox.append(packet)

    def receive(self, until):
        if not self.link.outbox:
            self.ns['agent_tick'](None)
        return self.link.outbox.popleft()

    def run_poll(self, count=2):
        # 手动驱动唯一 SHM owner，使同一次 poll 内环满、错帧等时序可完全重复。
        submit = self.chan._enqueue
        def exchange(*args):
            submit(*args)
            self.chan._exchange(self)
        with patch.object(self.chan, '_enqueue', side_effect=exchange):
            return list(self.chan.quote_batches(count, self.until))

    def test_empty_short_exact_and_slot_limit(self):
        for n in (0,1,2,5,8,10):
            with self.subTest(n=n):
                self.source.events = deque(range(n))
                limit = min(n,8)
                self.assertEqual(self.run_poll(), [list(range(i,min(i+2,limit))) for i in range(0,limit,2)] or [[]])
                self.assertEqual(list(self.source.events), list(range(limit,n)))
        self.assertEqual(len(self.sent),6)

    def test_new_ticks_not_in_original_grant_and_slow_proxy(self):
        self.source.events.extend(range(3))
        packet = self.chan._packet('PollQuotes', {'count':2, 'reply_slots':4}, self.until)
        self.link.inbox.append(packet)
        self.link.full = True
        self.ns['agent_tick'](None)
        self.assertEqual(list(self.source.events), [2])
        self.source.events.extend([3,4])
        self.ns['agent_tick'](None)
        self.assertEqual(list(self.source.events), [2,3,4])
        self.link.full = False
        self.ns['agent_tick'](None)
        frames = list(self.link.outbox)
        self.assertEqual([(f['quote_index'],f['quote_more'],f['result']['ticks']) for f in frames],
                         [(0,True,[0,1]), (1,False,[2])])
        self.assertTrue(all(f['id'] == packet['id'] for f in frames))
        self.assertEqual(list(self.source.events),[3,4])

    def test_completed_prefix_then_explicit_gap_or_disconnect(self):
        for outage in ('source','transport','sequence'):
            with self.subTest(outage=outage):
                self.setUp()
                self.source.events.extend(range(8))
                poll = _QuotePoll()
                args = {'count':2,'reply_slots':4}
                self.chan.pending.put(('PollQuotes', args, self.until, poll))
                receive = self.receive
                def interrupted(until):
                    if poll.replies.qsize() == 3:
                        if outage == 'transport':
                            raise OSError('disconnected')
                        if outage == 'sequence':
                            return {'quote_index':100}
                        self.source.lost = True
                    return receive(until)
                with patch.object(self, 'receive', side_effect=interrupted):
                    if outage == 'source':
                        self.chan._exchange(self)
                    else:
                        with self.assertRaises((OSError,ValueError)):
                            self.chan._exchange(self)
                stream = poll.batches(self.until)
                self.assertEqual([next(stream) for _ in range(3)], [[0,1],[2,3],[4,5]])
                with self.assertRaisesRegex(SourceError, 'OUT_OF_RANGE' if outage == 'source' else 'UNAVAILABLE'):
                    next(stream)
                self.assertEqual(len(self.sent),1)

    def test_poll_yields_at_grant_boundary_before_next_poll(self):
        self.source.events.extend(range(12))
        first, barrier, second = _QuotePoll(), Future(), _QuotePoll()
        args = {'count':1,'reply_slots':4}
        for op, params, future in (('PollQuotes',args,first),('Ping',{},barrier),('PollQuotes',args,second)):
            self.chan.pending.put((op,params,self.until,future))
        self.chan._exchange(self)
        self.assertEqual(list(first.batches(self.until)), [[0],[1],[2],[3]])
        self.assertFalse(barrier.done())
        self.chan._exchange(self)
        self.assertEqual(barrier.result(),{})
        self.assertFalse(second.done())
        self.chan._exchange(self)
        self.assertEqual(list(second.batches(self.until)), [[4],[5],[6],[7]])

    def test_old_pair_single_batch_and_bad_window_fail_closed(self):
        self.source.events.extend(range(5))
        self.cfg['transport'] = {'schema_version':'qmt.builtin-shm.v1'}
        self.assertEqual(self.run_poll(), [[0,1]])
        self.assertEqual(self.sent[0]['args'], {'count':2})
        self.link.inbox.append(self.chan._packet('PollQuotes',{'count':1,'reply_slots':3},self.until))
        self.ns['agent_tick'](None)
        self.assertTrue(self.link.closed)
        self.assertFalse(self.link.outbox)
