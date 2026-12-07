"""独立行情流接收；唯一I/O线程拥有认证代与同步消费回调，不使用HTTP或Journal。"""
from __future__ import annotations

from collections import deque
import math
import threading
import time

from guanheng_qmt_shm_agent.protocol import canonical
from guanheng_qmt_shm_agent.transport import LocalTransport
from guanheng_qmt_shm_agent.quote_stream_contract import (
    validate_settings, validate_bound_batch, validate_heartbeat, WARMUP_PROFILE_SCHEMA,
    WARMUP_COMPLETE_SCHEMA, WARMUP_READY_SCHEMA, NATIVE_BATCH_LIMIT, warmup_marker, validate_warmup_marker, transport_digest)


class QuoteStreamReceiver:
    """start等待listener就绪；on_batch(ticks, kind)只在本对象I/O线程同步调用。

    消费回调抛异常时停止整条流，保留未知消费结果；连接中断可在原代确认关闭后
    重新认证。close接收原monotonic绝对截止，超期仍由本对象持有线程及运输资源。
    """
    def __init__(self, *, settings, on_batch):
        self._settings = validate_settings(settings)
        self._symbols = frozenset(self._settings["symbols"])  # 初始化已核与认证合同一致，全帧复用。
        if not callable(on_batch):
            raise ValueError("quote stream callback required")
        self._on_batch = on_batch
        self._guard = threading.Lock()
        self._stop = threading.Event()
        self._entered = threading.Event()
        self.connected = threading.Event()
        self._thread = self._listener = self._session = self._transport = None
        self._close_deadline = None
        self._failure = self._cleanup_failure = None
        self.retained_error = None
        self._resources_closed = True
        self._phase = "new"
        self._generation = self._batches = self._ticks = self._heartbeats = 0
        self._heartbeat = None
        self._recent_disconnects = deque(maxlen=32)  # 本进程已认证代的最近断线，I/O线程写、状态快照复制。

    def _deadline(self, seconds):
        candidate = time.monotonic() + seconds
        with self._guard:
            return min(candidate, self._close_deadline) if self._close_deadline is not None else candidate

    def start(self):
        with self._guard:
            if self._thread is not None or self._stop.is_set():
                raise RuntimeError("quote stream receiver is single use")
            self._resources_closed = False
            self._phase = "starting"
            self._thread = threading.Thread(target=self._run, name="qmt-quote-stream-receiver", daemon=False)
            self._thread.start()
        deadline = time.monotonic() + self._settings["connect_seconds"]
        if not self._entered.wait(max(0., deadline - time.monotonic())):
            self.request_close()
            raise TimeoutError("quote stream listener startup deadline")
        with self._guard:
            listener = self._listener
        if listener is None:
            raise RuntimeError("quote stream listener startup failed")
        try:
            listener.wait_ready(deadline)
        except BaseException:
            self.request_close()
            raise
        return self

    def request_close(self):
        self._stop.set()
        self.connected.clear()
        # 只发布原运输stop，内核对象仍由原I/O线程关闭。
        with self._guard:
            listener, session = self._listener, self._session
        if listener is not None:
            listener.request_close()
        if session is not None:
            session.framer.request_close()

    def close(self, deadline):
        if type(deadline) not in (int, float) or not math.isfinite(deadline):
            raise ValueError("finite absolute close deadline required")
        with self._guard:
            if self._close_deadline is None or deadline < self._close_deadline:
                self._close_deadline = deadline
            original = self._close_deadline
            thread = self._thread
        self.request_close()
        if thread is threading.current_thread():
            raise RuntimeError("receiver cannot join its own callback thread")
        if thread is not None:
            thread.join(max(0., original - time.monotonic()))
            if thread.is_alive():
                raise TimeoutError("quote stream receiver close deadline")
        if not self.io_resources_closed:
            raise RuntimeError("quote stream receiver resources unresolved")
        return True

    @property
    def io_resources_closed(self):
        with self._guard:
            return self._resources_closed and (self._thread is None or not self._thread.is_alive())

    @property
    def closed_complete(self):
        return self._stop.is_set() and self.io_resources_closed

    def status(self):
        with self._guard:
            return {"phase": self._phase, "generation": self._generation,
                    "connected": self.connected.is_set(), "batches": self._batches,
                    "received_ticks": self._ticks, "heartbeats": self._heartbeats,
                    "failure": self._failure, "cleanup_failure": self._cleanup_failure,
                    "owner_pending": not self._resources_closed,
                    "heartbeat": None if self._heartbeat is None else dict(self._heartbeat),
                    "recent_disconnects": [dict(row) for row in self._recent_disconnects]}

    def _run(self):
        settings = self._settings
        try:
            while not self._stop.is_set():
                listener = session = transport = None
                consumer_failed = False
                receive_stage = operation = None
                try:
                    transport = LocalTransport(route=settings["route"], secret=settings["secret"],
                        max_frame=settings["max_frame"], profile=settings["profile"], transport=settings["transport"])
                    listener = transport.listen(wait_for_peer=True)
                    with self._guard:
                        self._transport, self._listener = transport, listener
                        self._phase = "listening"
                    self._entered.set()
                    if self._stop.is_set():
                        listener.request_close()
                    session = listener.accept(self._deadline(settings["connect_seconds"]))
                    with self._guard:
                        self._session = session
                    authenticated = session.handshake(self._deadline(settings["io_seconds"]), profile=settings["profile"])
                    if canonical(authenticated) != canonical(settings["profile"]):
                        raise ValueError("quote stream authenticated profile differs")
                    with self._guard:
                        self._generation += 1
                        self._phase = "receiving"
                        if not self._stop.is_set():
                            self.connected.set()
                    warmup = settings["profile"]["schema_version"] == WARMUP_PROFILE_SCHEMA
                    warmed = set()
                    warmup_complete = not warmup
                    receive_stage = "receiving" if warmup_complete else "warmup"
                    while not self._stop.is_set():
                        operation = "receive"
                        packet = session.receive(self._deadline(settings["io_seconds"]))
                        operation = "validate"
                        if type(packet) is dict and packet.get("schema_version") == WARMUP_COMPLETE_SCHEMA:
                            if not warmup or warmup_complete:
                                raise ValueError("unexpected quote warmup receipt")
                            validate_warmup_marker(packet, WARMUP_COMPLETE_SCHEMA, warmed)
                            # 先前每个Native回调均已成功返回，才沿同一Session确认本代集合。
                            # 这里没有延长I/O截止，也不把部分或未知写入认定为初始化成功。
                            operation = "confirm_warmup"
                            session.send(warmup_marker(WARMUP_READY_SCHEMA, warmed), self._deadline(settings["io_seconds"]))
                            warmup_complete = True
                            receive_stage = "receiving"
                        elif type(packet) is dict and packet.get("schema_version") == "qmt.quote-heartbeat.v1":
                            if not warmup_complete:
                                raise ValueError("quote heartbeat before initialization")
                            heartbeat = validate_heartbeat(packet, settings["profile"])
                            with self._guard:
                                self._heartbeat = heartbeat
                                self._heartbeats += 1
                        else:
                            batch = validate_bound_batch(packet, settings["profile"]["max_batch"], self._symbols)
                            if self._stop.is_set():
                                break
                            tick_count = len(batch["ticks"])
                            if not warmup_complete:
                                if (batch["kind"] != "snapshot" or tick_count > NATIVE_BATCH_LIMIT
                                        or warmed.intersection(batch["ticks"])):
                                    raise ValueError("quote warmup snapshot differs")
                            try:
                                if warmup and tick_count > NATIVE_BATCH_LIMIT:
                                    # 整帧已完全校验；仅在原接收owner切片，Native及分钟算法
                                    # 继续接收原200上限。任一子批失败保留既有效果，停止且不重放。
                                    rows = list(batch["ticks"].items())
                                    for index in range(0, len(rows), NATIVE_BATCH_LIMIT):
                                        self._on_batch(dict(rows[index:index+NATIVE_BATCH_LIMIT]), batch["kind"])
                                else:
                                    self._on_batch(batch["ticks"], batch["kind"])
                            except BaseException:
                                consumer_failed = True
                                raise
                            if not warmup_complete:
                                warmed.update(batch["ticks"])
                            with self._guard:
                                self._batches += 1
                                self._ticks += tick_count
                except BaseException as exc:
                    if consumer_failed:
                        with self._guard:
                            if self._failure is None:
                                self._failure = "consumer_failed"
                            self.retained_error = exc
                        self._stop.set()
                    elif not self._stop.is_set():
                        with self._guard:
                            self._failure = "connection_ended"
                            # 空闲监听和未认证失败不属于已建立报价流的断线。
                            if receive_stage is not None:
                                winerror = getattr(exc, "winerror", None)
                                reason = "transport_error"
                                if type(exc) is TimeoutError:
                                    reason = "deadline"
                                elif isinstance(exc, OSError) and exc.args == ("builtin SHM peer is closing",):
                                    reason = "peer_closed"
                                elif operation == "validate":
                                    reason = "invalid_packet"
                                self._recent_disconnects.append(dict(
                                    generation=self._generation,  # 失败的已认证代，后继重连另起代号。
                                    transport_sha256=transport_digest(session.framer),  # 对端同代关联，未知留空。
                                    at_ms=time.time_ns() // 1_000_000,  # 接收端墙钟的Unix毫秒，供对齐分钟缺口。
                                    stage=receive_stage,  # 断在初始化快照或正常接收阶段。
                                    operation=operation,  # 接收、校验或确认初始化的具体动作。
                                    reason=reason,  # 固定原因码，不输出任意异常文本。
                                    exception_kind=type(exc).__name__[:64],  # 原异常类型，有界且不发布原文。
                                    winerror=winerror if type(winerror) is int and 0 <= winerror <= 65535 else None,
                                    # 无合格Windows错误码时为未知。
                                ))
                finally:
                    self.connected.clear()
                    cleanup = None
                    # Session、listener和半构造transport始终在创建它们的原线程收口。
                    for owned in (session, listener, transport):
                        if owned is not None:
                            try:
                                owned.close()
                            except BaseException as exc:
                                if cleanup is None:
                                    cleanup = exc
                    closed = listener is None or listener.io_resources_closed
                    with self._guard:
                        if cleanup is not None or not closed:
                            self._cleanup_failure = "transport_close_unconfirmed"
                            if self.retained_error is None:
                                self.retained_error = cleanup
                            self._stop.set()
                        else:
                            self._session = self._listener = self._transport = None
                    if cleanup is not None or not closed:
                        break
                if not self._stop.is_set():
                    self._stop.wait(.05)
        finally:
            self.connected.clear()
            self._entered.set()
            with self._guard:
                self._resources_closed = self._cleanup_failure is None and self._listener is None and self._session is None
                self._phase = "closed" if self._resources_closed else "owner_pending"
