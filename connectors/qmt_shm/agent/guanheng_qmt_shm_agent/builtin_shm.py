# -*- coding: utf-8 -*-
"""Builtin-mmap Channel for the unchanged authenticated business Session.

The Host alone selects an immutable peer nonce. Concurrent Agent arrivals only
write an admission mailbox and cannot replace the selected peer or its frames.
Bounded single-writer slots carry complete reliable Session packets. Native
resource creation and protected ACL checks belong to builtin_shm_native.
"""
import hashlib
import hmac
import math
import mmap
import re
import struct
import sys
import threading
import time
from uuid import uuid4

from .protocol import ProtocolError, canonical, identity, wire_bytes, wire_message


# 本仓新配对版本；install-008无schema配置须重新配对，不能隐式转为此版本。
PROFILE_SCHEMA = 'qmt.builtin-shm.v1'
PIPELINED_PROFILE_SCHEMA = 'qmt.builtin-shm.v2'
MAGIC = b'QBIM0001'
HEADER_BYTES, SLOT_HEADER_BYTES = 256, 64
CLAIM_OFFSET, SELECTED_OFFSET = 96, 144
CLOSE_OFFSETS = {'host': 192, 'agent': 200}
MAX_SEQUENCE = 2 ** 53 - 1
# 轻量只读窗口和历史窗口分别组帧，两端共用白名单。
READ_WINDOW_OPS = ('GetAccount', 'GetInstrument')
HISTORY_WINDOW_OPS = ('QueryDailySuspensions', 'QueryAdjustmentFactors')
HISTORY_WIRE = 'bars-protobuf-v2'
QUOTE_WIRE = 'ticks-protobuf-v1'


def read_window_slots(transport):
    """业务端在已核验的传输配置上读取回包窗口。旧配对始终为一。"""
    if transport.get('schema_version') == PIPELINED_PROFILE_SCHEMA:
        return transport['agent_slots']
    return 1


def mapped_sizes(max_frame, agent_slots):
    """单槽与数据映射字节数。另一个 HEADER_BYTES 大小的映射用于会合。"""
    slot_bytes = ((SLOT_HEADER_BYTES + max_frame + 63) // 64) * 64
    return slot_bytes, HEADER_BYTES + (1 + agent_slots) * slot_bytes


class PendingIO(Exception):
    """当前槽尚未就绪；只供原截止内的显式非阻塞驱动继续推进。"""


class BuiltinMemoryProfile(object):
    """Trusted layout: bytes, seconds and actual Windows session, no defaults."""
    def __init__(self, config, route, max_frame, business_profile):
        # Aligned 64-bit sequence commits rely on this qualified Windows/x64
        # memory model. Other architectures require a separately verified
        # atomic-publication adapter rather than silently reusing this layout.
        if sys.platform != 'win32' or struct.calcsize('P') != 8 or 'AMD64' not in sys.version.upper():
            raise ValueError('builtin SHM requires qualified Windows AMD64 Python')
        if type(config) is not dict or config.get('kind') != 'builtin-shm':
            raise ValueError('invalid builtin SHM profile fields')
        fields = {'kind', 'schema_version', 'name', 'max_mapped_bytes', 'poll_seconds', 'windows_session_id'}
        schema = config.get('schema_version')
        proxy = type(business_profile) is dict and business_profile.get('schema') == 'qmt.proxy-agent.v1'
        if schema == PIPELINED_PROFILE_SCHEMA:
            from .quote_stream_contract import WARMUP_PROFILE_SCHEMA
            slots = config.get('agent_slots')
            if (set(config) != fields | {'agent_slots'} or type(slots) is not int or not 2 <= slots <= 16
                    or type(business_profile) is not dict):
                raise ValueError('invalid pipelined SHM layout')
            if not proxy and business_profile.get('schema_version') != WARMUP_PROFILE_SCHEMA:
                raise ValueError('unsupported pipelined SHM business profile')
        elif schema == PROFILE_SCHEMA and set(config) == fields:
            slots = 1
        else:
            raise ValueError('invalid builtin SHM profile fields')
        if proxy:
            declared = business_profile.get('agent_slots', 1)
            if type(declared) is not int or declared != slots:
                raise ValueError('proxy and transport agent_slots differ')
        self.agent_slots = slots  # Agent 到 Host 的循环槽数量，反向确认仍为一个槽。
        if not isinstance(config['name'], str) or not re.fullmatch(r'qmt-broker-[A-Za-z0-9_-]{1,80}', config['name']):
            raise ValueError('invalid builtin SHM private name')
        if type(max_frame) is not int or not 1024 <= max_frame <= 4194304:
            raise ValueError('invalid builtin SHM packet budget')
        if type(config['windows_session_id']) is not int or not 0 <= config['windows_session_id'] < 2 ** 32:
            raise ValueError('invalid builtin SHM Windows session')
        poll, maximum = config['poll_seconds'], config['max_mapped_bytes']
        if type(poll) not in (int, float) or not math.isfinite(poll) or not .001 <= poll <= .05:
            raise ValueError('invalid builtin SHM polling seconds')
        self.slot_bytes, self.mapped_bytes = mapped_sizes(max_frame, self.agent_slots)
        if type(maximum) is not int or not self.mapped_bytes + HEADER_BYTES <= maximum <= 67108864:
            raise ValueError('builtin SHM exceeds declared mapped-byte budget')
        self.max_frame, self.poll_seconds = max_frame, float(poll)
        self.session_id = config['windows_session_id']
        route_hash = hashlib.sha256(canonical(identity(route))).hexdigest()
        self.name = 'Local\\' + config['name'] + '-' + route_hash[:16]
        self.profile_hash = hashlib.sha256(canonical({'configuration': config, 'route': route,
            'max_frame': max_frame, 'mapped_bytes': self.mapped_bytes,
            'rendezvous_bytes': HEADER_BYTES,
            'business': business_profile, 'layout': MAGIC.decode('ascii')})).digest()


def _mac(secret, domain, value):
    return hmac.new(secret, MAGIC + domain + value, hashlib.sha256).digest()


def authenticated_header(view, profile, secret):
    """Check the fixed bounded header before any peer-controlled allocation."""
    value = bytes(view[:88])
    if (value[:8] != MAGIC or value[24:56] != profile.profile_hash or
            not hmac.compare_digest(value[56:88], _mac(secret, b'header', value[:56]))):
        raise ProtocolError('builtin SHM header authentication differs')
    return value[8:24]


class BuiltinMemoryFramer(object):
    """Single I/O owner; cross-thread close only signals its local stop Event."""
    def __init__(self, view, profile, secret, generation, role, stop=None, dispose=None):
        self.view, self.profile, self.secret, self.role = view, profile, secret, role
        self.generation, self._generation = generation.hex(), generation
        self._owner = threading.get_ident()
        self._stop = stop if stop is not None else threading.Event()
        self._dispose, self._closed, self._authenticated = dispose, False, False
        self._sent, self._received, self._peer = 0, 0, None

    def _check(self, *, arriving=False):
        if threading.get_ident() != self._owner:
            raise RuntimeError('builtin SHM I/O belongs to its original worker')
        if self._closed or self._stop.is_set():
            raise OSError('builtin SHM binding is closing')
        if authenticated_header(self.view, self.profile, self.secret) != self._generation:
            raise ProtocolError('builtin SHM generation changed')
        peer_role = 'agent' if self.role == 'host' else 'host'
        if struct.unpack('<Q', self.view[CLOSE_OFFSETS[peer_role]:CLOSE_OFFSETS[peer_role]+8])[0]:
            raise OSError('builtin SHM peer is closing')
        if not arriving and self._peer is not None:
            selected = bytes(self.view[SELECTED_OFFSET:SELECTED_OFFSET+48])
            if selected != self._claim(self._peer, b'selected'):
                raise ProtocolError('builtin SHM selected peer changed')

    def _claim(self, nonce, domain):
        return nonce + _mac(self.secret, domain, self._generation + self.profile.profile_hash + nonce)

    def _wait(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('builtin SHM deadline expired')
        self._stop.wait(min(remaining, self.profile.poll_seconds))

    def wait_peer(self, deadline, *, wait_for_peer=False):
        """Host独占认领一个对端；显式常驻模式只延续空闲等待。

        映射创建仍沿原deadline，认证握手在Session另用有限I/O期限。
        本循环只由原I/O线程读共享内存；stop唤醒后由同线程收口资源。
        """
        if type(wait_for_peer) is not bool:
            raise ValueError("explicit peer wait mode required")
        if self.role != 'host' or self._peer is not None:
            raise ProtocolError('builtin SHM peer admission has one Host owner')
        while True:
            self._check(arriving=True)
            value = bytes(self.view[CLAIM_OFFSET:CLAIM_OFFSET+48])
            if value[:16] != b'\0' * 16 and hmac.compare_digest(value, self._claim(value[:16], b'arrival')):
                if not wait_for_peer and time.monotonic() >= deadline:
                    raise TimeoutError('builtin SHM peer admission deadline expired')
                self._peer = value[:16]
                self.view[SELECTED_OFFSET:SELECTED_OFFSET+48] = self._claim(self._peer, b'selected')
                return
            if wait_for_peer:
                self._stop.wait(self.profile.poll_seconds)
            else:
                self._wait(deadline)

    def begin_join(self, deadline):
        if type(deadline) not in (int, float) or not math.isfinite(deadline) or time.monotonic() >= deadline:
            raise TimeoutError('builtin SHM peer admission deadline expired')
        self._peer = uuid4().bytes
        # A selected peer is immutable for this Host generation. Arrivals do
        # not touch either reliable slot until Host has chosen their nonce.
        self._check(arriving=True)
        selected = bytes(self.view[SELECTED_OFFSET:SELECTED_OFFSET+48])
        if selected != b'\0' * 48:
            if not hmac.compare_digest(selected, self._claim(selected[:16], b'selected')):
                raise ProtocolError('builtin SHM selected peer authentication differs')
            # 已认证旧对端仍占用本代：等待owner换代，不覆盖其nonce或关闭位。
            raise OSError('builtin SHM generation already has an authenticated Agent')
        claim = self._claim(self._peer, b'arrival')
        if time.monotonic() >= deadline:
            raise TimeoutError('builtin SHM peer admission deadline expired')
        self.view[CLAIM_OFFSET:CLAIM_OFFSET+48] = claim

    def try_join(self, deadline):
        """同一nonce/同一D检查选择结果；策略回调中没有等待。"""
        self._check(arriving=True)
        if time.monotonic() >= deadline:
            raise TimeoutError('builtin SHM peer selection deadline expired')
        selected = bytes(self.view[SELECTED_OFFSET:SELECTED_OFFSET+48])
        if hmac.compare_digest(selected, self._claim(selected[:16], b'selected')):
            if selected[:16] != self._peer:
                raise OSError('builtin SHM selected another authenticated Agent')
            if time.monotonic() >= deadline:
                raise TimeoutError('builtin SHM peer selection deadline expired')
            return
        raise PendingIO()

    def join(self, deadline):
        self.begin_join(deadline)
        while True:
            try:
                self.try_join(deadline)
                return
            except PendingIO:
                self._wait(deadline)

    def authenticated(self, generation):
        self._check()
        if generation != self.generation or self._authenticated or self._peer is None:
            raise ProtocolError('builtin SHM Session generation differs')
        self._authenticated = True

    def _slot(self, outbound, sequence):
        if (self.role == 'host') == outbound:
            return HEADER_BYTES, b'H', 1
        slots = self.profile.agent_slots
        index = (sequence - 1) % slots
        return HEADER_BYTES + (index + 1) * self.profile.slot_bytes, b'A', slots

    def _packet_mac(self, direction, sequence, packet):
        return _mac(self.secret, b'packet', self._generation + self.profile.profile_hash + self._peer
            + direction + struct.pack('<QI', sequence, len(packet)) + packet)

    def try_drain_sent(self, deadline):
        """检查本方向最后一帧的运输确认，不替代业务消费确认。"""
        self._check()
        if self._sent:
            offset, _, _ = self._slot(True, self._sent)
            if struct.unpack('<Q', self.view[offset+8:offset+16])[0] != self._sent:
                if time.monotonic() >= deadline:
                    raise TimeoutError('builtin SHM send deadline expired')
                raise PendingIO()

    def drain_sent(self, deadline):
        while True:
            try:
                return self.try_drain_sent(deadline)
            except PendingIO:
                self._wait(deadline)

    def try_send(self, value, deadline):
        self._check()
        packet = wire_bytes(value)
        self._try_send_packet(packet, deadline)
        return len(packet)

    def _try_send_packet(self, packet, deadline):
        self._check()
        if self._peer is None or not 1 <= len(packet) <= self.profile.max_frame or self._sent >= MAX_SEQUENCE:
            raise ProtocolError('builtin SHM frame exceeds its boundary')
        sequence = self._sent + 1
        offset, direction, slots = self._slot(True, sequence)
        previous = max(0, sequence - slots)
        if struct.unpack('<Q', self.view[offset+8:offset+16])[0] != previous:
            if time.monotonic() >= deadline:
                raise TimeoutError('builtin SHM send deadline expired')
            raise PendingIO()
        self._check()
        if time.monotonic() >= deadline:
            raise TimeoutError('builtin SHM send deadline expired')
        self.view[offset+64:offset+64+len(packet)] = packet
        self.view[offset+16:offset+24] = struct.pack('<II', len(packet), 0)
        self.view[offset+24:offset+56] = self._packet_mac(direction, sequence, packet)
        # Commit last. The writer cannot reuse this slot before receiver ACK.
        if time.monotonic() >= deadline:
            raise TimeoutError('builtin SHM send publication deadline expired')
        self.view[offset:offset+8] = struct.pack('<Q', sequence)
        self._sent = sequence

    def send(self, value, deadline):
        self._check()
        # 默认阻塞路径与原实现一样，只冻结一次完整packet。等待ACK期间
        # 调用方修改原dict不会改变已经开始的发送动作或复用未确认槽。
        packet = wire_bytes(value)
        while True:
            try:
                return self._try_send_packet(packet, deadline)
            except PendingIO:
                self._wait(deadline)

    def try_receive(self, deadline):
        expected = self._received + 1
        offset, direction, slots = self._slot(False, expected)
        self._check()
        sequence = struct.unpack('<Q', self.view[offset:offset+8])[0]
        if sequence == max(0, expected - slots):
            if time.monotonic() >= deadline:
                raise TimeoutError('builtin SHM deadline expired')
            raise PendingIO()
        if sequence != expected or sequence > MAX_SEQUENCE:
            raise ProtocolError('builtin SHM frame sequence differs')
        if time.monotonic() >= deadline:
            raise TimeoutError('builtin SHM receive deadline expired')
        size, reserved = struct.unpack('<II', self.view[offset+16:offset+24])
        if not 1 <= size <= self.profile.max_frame or reserved or bytes(self.view[offset+56:offset+64]) != b'\0' * 8:
            raise ProtocolError('builtin SHM frame length/reserved fields differ')
        packet = bytes(self.view[offset+64:offset+64+size])
        proof = bytes(self.view[offset+24:offset+56])
        self._check()
        if (struct.unpack('<Q', self.view[offset:offset+8])[0] != sequence or
                not hmac.compare_digest(proof, self._packet_mac(direction, sequence, packet))):
            raise ProtocolError('builtin SHM frame authentication differs')
        result = wire_message(packet)
        self._check()
        if time.monotonic() >= deadline:
            raise TimeoutError('builtin SHM decode deadline expired')
        self._received = sequence
        self.view[offset+8:offset+16] = struct.pack('<Q', sequence)
        return result

    def receive(self, deadline):
        while True:
            try:
                return self.try_receive(deadline)
            except PendingIO:
                self._wait(deadline)

    def request_close(self):
        self._stop.set()

    def close(self):
        """原I/O线程释放；失败保留尚未关闭的字段，随后同owner可继续收口。"""
        if threading.get_ident() != self._owner:
            self.request_close()
            return
        if self._closed:
            return
        self._stop.set()
        failure = None
        if self.view is not None:
            try:
                # 未被选中的到达者不能写活动连接的关闭位。
                selected = bytes(self.view[SELECTED_OFFSET:SELECTED_OFFSET+48])
                if (self.role == 'host' or self._peer is not None
                        and selected == self._claim(self._peer, b'selected')):
                    try:
                        generation = authenticated_header(self.view, self.profile, self.secret)
                    except ProtocolError:
                        generation = None
                    if generation == self._generation:
                        offset = CLOSE_OFFSETS[self.role]
                        self.view[offset:offset+8] = struct.pack('<Q', 1)
            except BaseException as exc:
                failure = exc
            try:
                self.view.close()
            except BaseException as exc:
                if failure is None:
                    failure = exc
            else:
                self.view = None
        if self._dispose is not None:
            try:
                self._dispose()
            except BaseException as exc:
                if failure is None:
                    failure = exc
            else:
                self._dispose = None
        self._closed = self.view is None and self._dispose is None
        if self._closed:
            self.secret = None
        if failure is not None:
            raise failure


class BuiltinMemoryConnector(object):
    """一个原I/O线程的建连owner；失败视图先成功释放，再允许继续探测。"""
    def __init__(self, profile, secret, stop=None):
        self.profile, self.secret = profile, secret
        self._owner = threading.get_ident()
        self._stop = stop if stop is not None else threading.Event()
        self._rendezvous, self._view, self._framer = None, None, None
        self._attempted = False

    def _check(self, deadline):
        if threading.get_ident() != self._owner:
            raise RuntimeError('builtin SHM connector belongs to its original worker')
        if self._stop.is_set():
            raise OSError('builtin SHM connect cancelled')
        if type(deadline) not in (int, float) or not math.isfinite(deadline) or time.monotonic() >= deadline:
            raise TimeoutError('builtin SHM connect deadline expired')

    def _release(self, attribute):
        value = getattr(self, attribute)
        if value is not None:
            value.close()
            setattr(self, attribute, None)

    def _wait(self, deadline):
        self._check(deadline)
        self._stop.wait(min(self.profile.poll_seconds, max(0, deadline-time.monotonic())))

    def connect(self, deadline):
        if self._attempted:
            raise OSError('builtin SHM connector has one connection attempt')
        self._attempted = True
        try:
            while True:
                self._check(deadline)
                self._rendezvous = mmap.mmap(-1, HEADER_BYTES, tagname=self.profile.name)
                self._check(deadline)
                try:
                    generation = authenticated_header(self._rendezvous, self.profile, self.secret)
                    if struct.unpack('<Q', self._rendezvous[CLOSE_OFFSETS['host']:CLOSE_OFFSETS['host']+8])[0]:
                        raise ProtocolError('builtin SHM Host rendezvous is closing')
                except ProtocolError:
                    # 缺名字只产生未认证小view；释放后在原D内等待原Host，不切后端。
                    self._release('_rendezvous')
                    self._wait(deadline)
                    continue
                self._release('_rendezvous')
                self._check(deadline)
                self._view = mmap.mmap(-1, self.profile.mapped_bytes,
                    tagname=self.profile.name+'-'+generation.hex())
                self._check(deadline)
                try:
                    if authenticated_header(self._view, self.profile, self.secret) != generation:
                        raise ProtocolError('builtin SHM data generation differs from rendezvous')
                except ProtocolError:
                    self._release('_view')
                    self._wait(deadline)
                    continue
                self._framer = BuiltinMemoryFramer(self._view, self.profile, self.secret,
                    generation, 'agent', self._stop)
                self._view = None
                self._framer.join(deadline)
                self._check(deadline)
                return self._framer
        except BaseException:
            try:
                self.close()
            except BaseException:
                pass  # 原异常继续上抛，失败资源仍在此owner的字段内。
            raise

    def close(self):
        self._stop.set()
        if threading.get_ident() != self._owner:
            return
        failure = None
        for attribute in ('_framer', '_view', '_rendezvous'):
            try:
                self._release(attribute)
            except BaseException as exc:
                if failure is None:
                    failure = exc
        if failure is not None:
            raise failure


def connect(profile, secret, deadline, stop=None, _owner=None):
    """LocalTransport在I/O前持有_owner；Agent只用内建mmap，不打开文件或DLL。"""
    connector = _owner if _owner is not None else BuiltinMemoryConnector(profile, secret, stop)
    return connector.connect(deadline)
