"""只读快照合并的 FIFO、截止时刻、帧限和失败隔离。"""
from concurrent.futures import Future
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT/'src/QmtAdapters'), str(ROOT/'connectors/qmt_shm/agent')]
from shm.channel import Channel, SourceError, _RequestQueue

A, B, C = '510300.SH', '510500.SH', '510050.SH'


class Session:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def send(self, packet, until):
        self.calls.append(packet)

    def receive(self, until):
        packet = self.calls[-1]
        return dict(v=1, id=packet['id'], **self.answer(packet, until))


def answer(packet, until):
    if packet['op'] != 'GetSnapshot':
        return {'result': {}}
    codes = packet['args']['codes']
    return {'result': {'ticks': [{'instrument': {'stock_code': c}} for c in codes if c != B],
                       'unavailable': [{'stock_code': B}] if B in codes else []}}


class SnapshotQueueTest(unittest.TestCase):
    def setUp(self):
        self.channel = Channel.__new__(Channel)
        self.channel.settings = dict(io_seconds=2, max_frame=2**21)
        self.channel.pending = _RequestQueue(32)
        self.channel.stop = threading.Event()
        self.session = Session(answer)

    def submit(self, codes, *, op='GetSnapshot', deadline=None):
        future = Future()
        self.channel.pending.put((op, {'codes': codes}, time.monotonic()+2 if deadline is None else deadline, future))
        return future

    def test_projection_command_barrier_and_no_cached_response(self):
        first, second = self.submit([A,B]), self.submit([B,C])
        barrier, after = self.submit([], op='GetAccount'), self.submit([A])
        self.channel._exchange(self.session)
        self.assertEqual(len(self.session.calls),1)
        self.assertEqual(self.session.calls[0]['args']['codes'], sorted([A,B,C]))
        for future, code in ((first,A),(second,C)):
            value = future.result()
            self.assertEqual(value, {'ticks':[{'instrument': {'stock_code':code}}], 'unavailable':[{'stock_code':B}]})
        self.assertFalse(after.done())
        self.channel._exchange(self.session)
        self.channel._exchange(self.session)
        self.assertEqual(barrier.result(),{})
        self.assertEqual(after.result()['ticks'][0]['instrument']['stock_code'], A)
        self.assertEqual([r['op'] for r in self.session.calls],['GetSnapshot','GetAccount','GetSnapshot'])

    def test_expired_cancelled_and_frame_budget(self):
        self.channel.settings['max_frame'] = 1024+12
        expired = self.submit([A],deadline=time.monotonic()-1)
        cancelled, first, duplicate, second = [self.submit([c]) for c in (A,A,A,B)]
        cancelled.cancel()
        self.channel._exchange(self.session)
        self.assertEqual(expired.exception().code,'DEADLINE_EXCEEDED')
        self.assertTrue(cancelled.cancelled())
        self.assertEqual(first.result(), duplicate.result())
        self.assertFalse(second.done())
        self.channel._exchange(self.session)
        self.assertEqual([p['args']['codes'] for p in self.session.calls], [[A],[B]])

    def test_invalid_group_isolates_bad_single_and_local_deadline(self):
        now = time.monotonic()
        short, good, bad = self.submit([A],deadline=now+.03), self.submit([B]), self.submit([C])
        def fault(packet, wire_deadline):
            if len(packet['args']['codes']) > 1:
                return {'result': {'ticks': []}}   # 合并回复缺字段。
            if packet['args']['codes'] == [A]:
                self.assertGreater(wire_deadline, now+1)
                self.assertLess(packet['expires_ms'], int((time.time()+.1)*1000))
                clock.return_value = now+.05
            if packet['args']['codes'] == [C]:
                return {'result': {'ticks': [], 'unavailable':[{'stock_code':A}]}}
            return answer(packet, wire_deadline)
        with patch('shm.channel.time.monotonic',return_value=now) as clock:
            self.channel._exchange(Session(fault))
        self.assertEqual(short.exception().code,'DEADLINE_EXCEEDED')
        self.assertEqual(good.result()['unavailable'],[{'stock_code':B}])
        self.assertEqual(bad.exception().code,'DATA_LOSS')

    def test_agent_frame_rejection_and_transport_interruption(self):
        def limited(packet, until):
            if len(packet['args']['codes']) > 1:
                return {'error':'RESOURCE_EXHAUSTED'}
            return answer(packet, until)
        first,second=self.submit([A]),self.submit([B])
        session=Session(limited)
        self.channel._exchange(session)
        self.assertEqual(len(session.calls),3)
        self.assertTrue(first.result()['ticks'] and second.result()['unavailable'])
        for exc in (ValueError('invalid frame'), OSError('disconnected')):
            first,second=self.submit([A]),self.submit([B])
            with patch.object(session,'receive',side_effect=exc), self.assertRaises(type(exc)):
                self.channel._exchange(session)
            self.assertTrue(all(isinstance(f.exception(), SourceError) and f.exception().code=='UNAVAILABLE'
                                for f in (first,second)))
