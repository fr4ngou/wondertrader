"""真实 WinSHM 的报价多帧在途、原顺序与反向确认。"""
import ctypes
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from guanheng_qmt_shm_agent.builtin_shm import BuiltinMemoryProfile, PendingIO
from guanheng_qmt_shm.quote_stream import QuoteStreamReceiver
from guanheng_qmt_shm_agent.quote_stream_contract import WARMUP_PROFILE_SCHEMA, symbols_digest
from guanheng_qmt_shm_agent.strategy_tick import TickQuoteAgent
from guanheng_qmt_shm_agent.transport import LocalTransport

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="requires real Windows SHM")


def configuration(slots):
    session = ctypes.c_uint()
    assert ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
    name = "qmt-broker-" + uuid4().hex
    transport = dict(kind="builtin-shm", schema_version="qmt.builtin-shm.v1",
                     name=name, windows_session_id=session.value, poll_seconds=.001,
                     max_mapped_bytes=65536)
    if slots > 1:
        transport.update(schema_version="qmt.builtin-shm.v2", agent_slots=slots)
    return dict(route=dict(route_id=name, executor_id="quote-fixture", route_epoch=1),
                secret=os.urandom(32), max_frame=1024,
                profile=dict(schema_version=WARMUP_PROFILE_SCHEMA), transport=transport)


@pytest.mark.parametrize("slots", [1, 16])
def test_quote_transport_queues_until_full_then_reuses_acknowledged_slots(slots):
    settings = configuration(slots)
    host_transport = LocalTransport(**settings)
    listener = host_transport.listen(wait_for_peer=True)
    drain = threading.Event()
    received = []
    deadline = time.monotonic() + 8

    def consume():
        session = listener.accept(deadline)
        try:
            session.handshake(deadline, profile=settings["profile"])
            assert drain.wait(max(0, deadline - time.monotonic()))
            for _ in range(slots * 2 + 1):
                received.append(session.receive(deadline)["index"])
            session.send({"received": len(received)}, deadline)
            return session.receive(deadline)
        finally:
            session.close()
            listener.close()
            host_transport.close()

    with ThreadPoolExecutor(max_workers=1) as worker:
        result = worker.submit(consume)
        transport = LocalTransport(**settings)
        try:
            listener.wait_ready(deadline)
            session = transport.connect(deadline)
            try:
                assert session.handshake(deadline) == settings["profile"]
                for index in range(slots):
                    session.send({"index": index}, deadline)
                # 下一个物理槽尚未被消费，不能覆盖。按原 Session 序号随后继续。
                with pytest.raises(PendingIO):
                    session.framer.try_send(session.outgoing({"index": slots}), deadline)
                drain.set()
                for index in range(slots, slots * 2 + 1):
                    session.send({"index": index}, deadline)
                assert session.receive(deadline) == {"received": slots * 2 + 1}
                session.send({"close": True}, deadline)
                assert result.result(timeout=max(.1, deadline - time.monotonic())) == {"close": True}
                assert received == list(range(slots * 2 + 1))
            finally:
                session.close()
        finally:
            drain.set()
            transport.close()


def test_quote_pipeline_capacity_and_profile_are_explicit():
    settings = configuration(16)
    config = settings["transport"]
    route, frame, business = (settings[key] for key in ("route", "max_frame", "profile"))
    layout = BuiltinMemoryProfile(config, route, frame, business)
    assert layout.mapped_bytes == 256 + 17 * layout.slot_bytes
    with pytest.raises(ValueError):
        BuiltinMemoryProfile(config, route, frame, {"schema_version": "qmt.read-profile.v6"})
    with pytest.raises(ValueError):
        BuiltinMemoryProfile(dict(config, max_mapped_bytes=4096), route, frame, business)



class QuoteContext:
    def subscribe_whole_quote(self, venues, callback):
        self.callback = callback
        return 1

    def unsubscribe_quote(self, token):
        assert token == 1


def test_quote_pipeline_resubscribes_on_a_new_host_generation():
    settings = configuration(16)
    settings["max_frame"] = 2048
    settings.update(connect_seconds=4, io_seconds=3, symbols=["510300.SH"])
    settings["profile"].update(max_symbols=1, max_batch=1, max_pending_ticks=16,
                               symbols_sha256=symbols_digest(settings["symbols"]))
    context = QuoteContext()
    seen = []
    host = QuoteStreamReceiver(settings=settings, on_batch=lambda ticks, kind: seen.append((kind, ticks)))
    source = TickQuoteAgent(context, settings=settings)
    expiry = time.monotonic() + 10

    def drive(until):
        while time.monotonic() < expiry:
            source.tick()
            if until():
                return
            time.sleep(.01)
        pytest.fail("quote stream did not advance in the fixture window")

    sample = dict(time=1795743300000, lastPrice=4.1, open=4., high=4.2, low=3.9,
                  lastClose=4.05, volume=100, amount=410.)
    host.start()
    try:
        source.start()
        context.callback({"510300.SH": sample})
        drive(lambda: source.connected.is_set() and host.status()["heartbeats"] > 0)
        host.close(time.monotonic() + 3)
        host = QuoteStreamReceiver(settings=settings, on_batch=lambda ticks, kind: seen.append((kind, ticks)))
        host.start()
        drive(lambda: source.generation == 2 and source.connected.is_set()
              and host.status()["heartbeats"] > 0)
        updated = dict(sample, time=sample["time"] + 1, volume=101, amount=414.1)
        context.callback({"510300.SH": updated})
        drive(lambda: ("incremental", {"510300.SH": updated}) in seen)
        assert source.status()["overflows"] == 0
    finally:
        source.request_close()
        source.close(time.monotonic() + 3)
        host.close(time.monotonic() + 3)



def test_cold_writer_limits_inflight_frames_until_ready():
    settings = configuration(16)
    symbols = ["%06d.SH" % index for index in range(601)]
    settings.update(max_frame=131072, connect_seconds=4, io_seconds=3, symbols=symbols)
    settings["transport"]["max_mapped_bytes"] = 4 * 1024 * 1024
    settings["profile"].update(max_symbols=len(symbols), max_batch=len(symbols),
                               max_pending_ticks=4096, symbols_sha256=symbols_digest(symbols))
    first = threading.Event()
    resume = threading.Event()

    def consume(ticks, kind):
        first.set()
        assert resume.wait(3)

    context = QuoteContext()
    host = QuoteStreamReceiver(settings=settings, on_batch=consume)
    agent = TickQuoteAgent(context, settings=settings)
    sample = dict(time=1795743300000, lastPrice=4.1, open=4., high=4.2, low=3.9,
                  lastClose=4.05, volume=100, amount=410.)
    host.start()
    try:
        agent.start()
        context.callback(dict.fromkeys(symbols, sample))
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and agent.status()["sent_ticks"] < 128:
            agent.tick()
            time.sleep(.01)
        assert first.is_set()
        # 刻意继续推动QMT定时器，此时原生的第一批仍未返回。
        for _ in range(12):
            agent.tick()
            time.sleep(.01)
        assert agent.status()["sent_ticks"] == 128
        assert agent.status()["startup_phase"] == "warming"
        assert not agent.connected.is_set()
        resume.set()
        while time.monotonic() < deadline and not host.status()["heartbeats"]:
            agent.tick()
            time.sleep(.01)
        assert host.status()["heartbeats"]
        assert host.status()["received_ticks"] == 2 * len(symbols)
    finally:
        resume.set()
        agent.request_close()
        agent.close(time.monotonic() + 3)
        host.close(time.monotonic() + 3)
