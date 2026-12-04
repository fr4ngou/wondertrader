"""配对选择、认证环形缓冲的满槽回压、顺序、换代与损坏帧。"""
import hashlib
import hmac
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT/'src/QmtAdapters'), str(ROOT/'connectors/qmt_shm/agent'),
                str(ROOT/'connectors/qmt_shm/host')]
from guanheng_qmt_shm_agent import builtin_shm as shm
from guanheng_qmt_shm_agent.protocol import ProtocolError
from proxy.pair import shm_transport


class ReplyRingTest(unittest.TestCase):
    route = dict(route_id='mock', executor_id='qmt-proxy', route_epoch=1)
    profile = dict(schema='qmt.proxy-agent.v1')

    def layout(self, profile, **overrides):
        config = shm_transport(profile, 'mock', 0, 2048)
        config.update(overrides)
        # 字节级测试使用内存数组。真实的 Windows 映射与握手另由无影 E2E 覆盖。
        with patch.object(shm, 'sys', SimpleNamespace(platform='win32', version='AMD64')):
            return shm.BuiltinMemoryProfile(config, self.route, 2048, profile)

    def test_budget_and_pair_identity(self):
        v1 = self.layout(self.profile)
        old = shm_transport(self.profile, 'mock', 0, 2048)
        self.assertEqual((v1.agent_slots, old['schema_version'], old['max_mapped_bytes']),
                         (1, 'qmt.builtin-shm.v1', 8388608))
        self.assertNotIn('agent_slots', old)
        self.assertEqual(shm.read_window_slots(old), 1)
        with self.assertRaisesRegex(ValueError, 'proxy and transport'):
            self.layout(self.profile, schema_version=shm.PIPELINED_PROFILE_SCHEMA, agent_slots=2)
        for slots in (2, 8, 16):
            profile = dict(self.profile, agent_slots=slots)
            transport = shm_transport(profile, 'mock', 0, 2048)
            layout = self.layout(profile)
            self.assertEqual(shm.read_window_slots(transport), slots)
            self.assertEqual(transport['max_mapped_bytes'], layout.mapped_bytes + shm.HEADER_BYTES)
            self.assertNotEqual(layout.profile_hash, v1.profile_hash)
            with self.assertRaises(ValueError):
                self.layout(profile, max_mapped_bytes=layout.mapped_bytes + shm.HEADER_BYTES - 1)
            with self.assertRaises(ValueError):
                self.layout(profile, agent_slots=3)
        for slots in (True, 0, -1, 17, '8', 1.5):
            with self.assertRaisesRegex(ValueError, 'agent_slots'):
                shm_transport(dict(self.profile, agent_slots=slots), 'mock', 0, 2048)

    def test_poll_interval_is_explicit_in_the_authenticated_profile(self):
        for slots in (1, 8):
            profile = self.profile if slots == 1 else dict(self.profile, agent_slots=slots)
            baseline = self.layout(profile)
            self.assertEqual(baseline.poll_seconds, .005)
            for ms in (1, 2, 5, 50):
                layout = self.layout(dict(profile, shm_poll_ms=ms))
                self.assertEqual((layout.poll_seconds, layout.agent_slots), (ms / 1000.0, slots))
                self.assertNotEqual(layout.profile_hash, baseline.profile_hash)
            for bad in (None, True, 0, -1, 51, 2.5, '1'):
                with self.assertRaisesRegex(ValueError, 'shm_poll_ms'):
                    self.layout(dict(profile, shm_poll_ms=bad))

    def test_full_ring_reuses_only_acked_slots_and_rejects_corruption(self):
        layout = self.layout(dict(self.profile, agent_slots=2))
        view = bytearray(layout.mapped_bytes)
        generation = bytes(range(16))
        key = bytes(range(32))
        view[:56] = shm.MAGIC + generation + layout.profile_hash
        view[56:88] = hmac.new(key, shm.MAGIC + b'header' + view[:56], hashlib.sha256).digest()
        agent = shm.BuiltinMemoryFramer(view, layout, key, generation, 'agent')
        host = shm.BuiltinMemoryFramer(view, layout, key, generation, 'host')
        deadline = time.monotonic() + 2
        agent.begin_join(deadline)
        host.wait_peer(deadline)
        agent.try_join(deadline)
        agent.try_send({'n': 1}, deadline)
        agent.try_send({'n': 2}, deadline)
        with self.assertRaises(shm.PendingIO):
            agent.try_send({'n': 3}, deadline)
        self.assertEqual(host.try_receive(deadline), {'n': 1})
        agent.try_send({'n': 3}, deadline)
        self.assertEqual(host.try_receive(deadline), {'n': 2})
        slot = shm.HEADER_BYTES + layout.slot_bytes
        view[slot + shm.SLOT_HEADER_BYTES] ^= 1
        with self.assertRaisesRegex(ProtocolError, 'authentication'):
            host.try_receive(deadline)
        self.assertEqual(int.from_bytes(view[slot+8:slot+16], 'little'), 1)
        # 用相同的密钥和布局发布新一代，旧 reader 必须在确认任何槽之前终止。
        view[8:24] = bytes(reversed(generation))
        view[56:88] = hmac.new(key, shm.MAGIC + b'header' + view[:56], hashlib.sha256).digest()
        with self.assertRaisesRegex(ProtocolError, 'generation changed'):
            host.try_receive(deadline)


if __name__ == '__main__':
    unittest.main()
