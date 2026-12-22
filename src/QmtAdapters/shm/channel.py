"""Proxy 独占已配对的 Windows SHM；失联后绝不重派在途请求。"""
import queue
import logging
import threading
import time
import uuid
from contextvars import ContextVar
from concurrent.futures import CancelledError, Future, TimeoutError as FutureTimeout

from guanheng_qmt_shm_agent.transport import LocalTransport
from guanheng_qmt_shm_agent.builtin_shm import HISTORY_WINDOW_OPS, HISTORY_WIRE, QUOTE_WIRE, READ_WINDOW_OPS, read_window_slots
from guanheng_qmt_shm_agent.protocol import canonical
from shm.logon import interactive_session, verify_pinned_session

# 仅在当前 RPC 的同步调用栈内可见。取消尚在队列的历史读，不中止已派发的帧。
history_cancel_hook = ContextVar('history_cancel_hook', default=None)

HISTORY_OPS = ('QueryBars', 'QueryDailySuspensions', 'QueryAdjustmentFactors')
POLL_OVERTAKE_OPS = HISTORY_OPS
CANCELLABLE_OPS = HISTORY_OPS
_TRADE_OPS = ('PlaceLimitOrder', 'CancelOrder')


class SourceError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class SourceNotDispatched(SourceError):
    """本机通道或经认证的 Agent 明确证实本次请求未调用 SDK。"""


class TradeDispatchTimeout(SourceError):
    def __init__(self, response):
        super().__init__('DEADLINE_EXCEEDED')
        self.response = response


class SourceQueueFull(SourceNotDispatched):
    """请求尚未进入本机 FIFO。对外仍返回 RESOURCE_EXHAUSTED，来源帧和游标未被消费。"""
    def __init__(self):
        super().__init__('RESOURCE_EXHAUSTED')


class _QuotePoll(Future):
    """SHM 单写者与行情维护线程之间的回复队列；最多为本次获准的槽数加一个结束标记。"""
    def __init__(self):
        super().__init__()
        self.replies = queue.Queue()
        self.add_done_callback(lambda _: self.replies.put(None))

    def batches(self, deadline):
        while True:
            try:
                batch = self.replies.get(timeout=max(0, deadline - time.monotonic()))
            except queue.Empty:
                self.cancel()
                raise SourceError('DEADLINE_EXCEEDED')
            if batch is None:
                self.result()  # 先交付已认证批次，再让消费方看见终止错误并重建游标。
                return
            yield batch


def quote_rows(result, capture):
    """全推只解码一次。批次类型、游标和缺口标记只能由 Proxy 设置。"""
    if not isinstance(result, dict):
        raise SourceError('DATA_LOSS')
    if not capture:
        if not isinstance(result.get('ticks'), list):
            raise SourceError('DATA_LOSS')
        return result['ticks']
    from google.protobuf.message import DecodeError
    from qmt.proxy.v1.market_pb2 import TickBatch

    if (set(result) != {'shape', 'protobuf'} or result['shape'] != 'ticks'
            or not isinstance(result['protobuf'], bytes)):
        raise SourceError('DATA_LOSS')
    try:
        batch = TickBatch.FromString(result['protobuf'])
    except DecodeError:
        raise SourceError('DATA_LOSS') from None
    if any(field.name != 'ticks' for field, _ in batch.ListFields()):
        raise SourceError('DATA_LOSS')
    return batch.ticks


def _snapshot_rows(result, expected):
    """Agent 的快照和无报价代码必须互斥，合在一起恰好覆盖这次源查询。"""
    try:
        quotes = {row['instrument']['stock_code']: row for row in result['ticks']}
        missing = {row['stock_code']: row for row in result['unavailable']}
        if (quotes.keys() | missing.keys() == expected and not quotes.keys() & missing.keys()
                and len(quotes) == len(result['ticks']) and len(missing) == len(result['unavailable'])):
            return quotes, missing
    except (KeyError, TypeError):
        pass
    raise SourceError('DATA_LOSS')


class _RequestQueue(queue.Queue):
    _last_poll = False

    def put_poll(self, item):
        # 行情维护线程只有一个在途轮询，额外保留一个名额。
        with self.not_empty:
            if self.maxsize and self._qsize() >= self.maxsize + 1:
                raise queue.Full
            self._put(item)
            self.not_empty.notify()

    def _get(self):
        # 只允许一次轮询越过连续的历史查询，下一次优先推进队首。
        if not self._last_poll and self.queue[0][0] in POLL_OVERTAKE_OPS:
            for i, item in enumerate(self.queue):
                if item[0] == 'PollQuotes':
                    del self.queue[i]
                    self._last_poll = True
                    return item
                if item[0] not in POLL_OVERTAKE_OPS:
                    break
        item = super()._get()
        self._last_poll = item[0] == 'PollQuotes'
        return item

    def take_adjacent_reads(self, limit, allowed=READ_WINDOW_OPS):
        """只取已经排队的同类只读操作，第一条其他操作保留在队首。"""
        reads = []
        with self.mutex:
            while len(reads) < limit and self.queue and self.queue[0][0] in allowed:
                reads.append(super()._get())
            if reads:
                self.not_full.notify_all()
        return reads

    def take_adjacent_snapshots(self, first_codes, max_frame):
        """只移出连续快照；保留后续操作的 FIFO 次序及原通道的帧预算。"""
        additional = []
        codes = set(first_codes)
        with self.mutex:
            while self.queue:
                op, args, _, _ = self.queue[0]
                if op != 'GetSnapshot' or args.keys() != {'codes'}:
                    break
                merged = codes.union(args['codes'])
                # 沪深完整代码均为 9 字节 ASCII，JSON 数组每项含引号和分隔符。
                # 沿用 Agent 为签名帧元数据保留的 1024 字节余量。
                if len(merged) * 12 + 1024 > max_frame:
                    break
                additional.append(self._get())
                codes = merged
            if additional:
                self.not_full.notify_all()
        return additional


class Channel:
    def __init__(self, settings):
        self.settings = settings
        # 在 serve 启动线程前校验终端版本、映射尺寸和布局，让部署错误直接可见。
        self.login_session = interactive_session(settings['profile'])
        self._transport()
        if self.login_session is None:
            verify_pinned_session(settings['transport'])
        self.stop = threading.Event()
        self.ready = threading.Event()
        self.pending = _RequestQueue(maxsize=settings["max_pending"])
        self.generation = 0
        self.history_wire = False
        self._quotes_active = False
        self.worker = threading.Thread(target=self._run, name="qmt-proxy-shm")
        self.listener = None
        self.lock = threading.Lock()

    def _transport(self):
        transport = LocalTransport(**transport_args(self.settings))
        if self.login_session is not None:
            # 仅设置本机 listener 的会话准入。配对日的原始配置、路由、SID 与握手指纹仍然冻结。
            transport.shm_profile.session_id = self.login_session
        return transport

    def start(self):
        self.worker.start()

    def connection_status(self):
        """报告本机握手代、连接状态和传输线程存活，不向 Agent 发起探针。"""
        with self.lock:
            return self.generation, self.ready.is_set(), self.worker.is_alive()

    def call(self, operation, args, deadline):
        future = Future()
        register = history_cancel_hook.get()
        if operation in CANCELLABLE_OPS and register is not None:
            if not register(future.cancel):
                raise SourceNotDispatched('CANCELLED')
        self._enqueue(operation, args, deadline, future)
        try:
            result = future.result(timeout=max(0, deadline - time.monotonic()))
        except CancelledError:
            raise SourceNotDispatched('CANCELLED') from None
        except FutureTimeout:
            if future.cancel():
                raise SourceNotDispatched("DEADLINE_EXCEEDED")
            if operation in _TRADE_OPS:
                raise TradeDispatchTimeout(future) from None
            raise SourceError("DEADLINE_EXCEEDED")
        if operation in _TRADE_OPS and deadline <= time.monotonic():
            raise TradeDispatchTimeout(future)
        return result

    def _enqueue(self, operation, args, deadline, future):
        # 同一临界区核验当前代并接纳请求，避免旧代断开清空后才把写命令插入新代。
        with self.lock:
            if self.stop.is_set() or not self.ready.is_set():
                raise SourceNotDispatched("UNAVAILABLE")
            # RPC 做完权限检查后，连接可能已重建并换成旧 Agent。
            if operation == 'QueryBars' and not self.history_wire:
                raise SourceNotDispatched('FAILED_PRECONDITION')
            try:
                item = (operation, args, deadline, future)
                if operation == 'PollQuotes':
                    self.pending.put_poll(item)
                else:
                    self.pending.put_nowait(item)
            except queue.Full:
                raise SourceQueueFull() from None

    def quote_batches(self, count, deadline):
        """旧配对取一批；环形配对一次轮询按到达顺序交付多批，各批保留独立游标。"""
        slots = read_window_slots(self.settings.get('transport', {}))
        if slots == 1:
            result = self.call('PollQuotes', {'count': count}, deadline)
            yield quote_rows(result, 'collection' in self.settings['profile'])
            return
        poll = _QuotePoll()
        self._enqueue('PollQuotes', {'count': count, 'reply_slots': slots}, deadline, poll)
        yield from poll.batches(deadline)

    def close(self):
        with self.lock:
            self.stop.set()
            self.ready.clear()
            if self.listener:
                self.listener.request_close()
        self.worker.join()

    def _retire_generation(self):
        """先关闭入队并摘下本代未派发的请求，再在锁外唤醒调用者。"""
        failed = []
        with self.lock:
            self.ready.clear()
            self.history_wire = False
            self.listener = None
            while True:
                try:
                    failed.append(self.pending.get_nowait()[-1])
                except queue.Empty:
                    break
        for future in failed:
            if future.set_running_or_notify_cancel():
                future.set_exception(SourceNotDispatched("UNAVAILABLE"))

    def _run(self):
        while not self.stop.is_set():
            transport = self._transport()
            listener = transport.listen(wait_for_peer=True)
            with self.lock:
                if self.stop.is_set():
                    listener.close()
                    return
                self.listener = listener
            try:
                session = listener.accept(time.monotonic() + self.settings["connect_seconds"])
                session.handshake(time.monotonic() + self.settings["io_seconds"], self.settings["profile"])
                # 认证完成、开放入队前协商。旧 Agent 的空响应禁止派发 K 线。
                required = {'history_wire': HISTORY_WIRE}
                if 'collection' in self.settings['profile']:
                    required['quote_wire'] = QUOTE_WIRE
                caps = self._request(session, 'Ping', required, time.monotonic() + self.settings['io_seconds'])
                if 'quote_wire' in required and caps != required:
                    logging.error('QMT collection Agent requires an update for %s', QUOTE_WIRE)
                    raise SourceError('FAILED_PRECONDITION')
                with self.lock:
                    if self.stop.is_set():
                        return
                    self.history_wire = caps == required
                    self._quotes_active = False
                    self.generation += 1
                    self.ready.set()
                logging.info("QMT Agent authenticated SHM generation=%d", self.generation)
                while not self.stop.is_set():
                    self._exchange(session)
            except (OSError, ValueError, TimeoutError, SourceError) as error:
                if self.ready.is_set():
                    logging.warning("QMT SHM generation=%d disconnected (%s)", self.generation, type(error).__name__)
            finally:
                self._retire_generation()
                listener.close()
            self.stop.wait(self.settings["reconnect_seconds"])

    def _exchange(self, session):
        budget = self.settings["io_seconds"]
        try:
            op, args, deadline, future = self.pending.get(timeout=budget / 4)
        except queue.Empty:
            op, args, deadline, future = "Ping", {}, time.monotonic() + budget, None
        group = [(op, args, deadline, future)]
        if op == 'GetSnapshot' and args.keys() == {'codes'}:
            group.extend(self.pending.take_adjacent_snapshots(args['codes'], self.settings['max_frame']))
        elif op in READ_WINDOW_OPS:
            slots = read_window_slots(self.settings.get('transport', {}))
            if slots > 1:
                group.extend(self.pending.take_adjacent_reads(slots - 1))
        elif (op in HISTORY_WINDOW_OPS and self.history_wire and not self._quotes_active
              and not self.settings['profile'].get('trade_binding')
              and read_window_slots(self.settings.get('transport', {})) > 1):
            group.extend(self.pending.take_adjacent_reads(1, HISTORY_WINDOW_OPS))
        live = []
        for item in group:
            target = item[3]
            if target is None or target.set_running_or_notify_cancel():
                if target is not None and item[2] <= time.monotonic():
                    target.set_exception(SourceNotDispatched('DEADLINE_EXCEEDED'))
                else:
                    live.append(item)
        try:
            if live and isinstance(future, _QuotePoll):
                self._quote_window(session, *live[0])
            elif len(live) > 1 and op in READ_WINDOW_OPS + HISTORY_WINDOW_OPS:
                self._read_window(session, live)
            elif len(live) > 1:
                self._snapshots(session, live)
            elif live:
                self._single(session, *live[0])
        except Exception:
            # 中断当代连接。已发出的请求不重派，尚未取得回复的调用都能及时退出。
            for _, _, _, target in live:
                if target is not None and not target.done():
                    target.set_exception(SourceError('UNAVAILABLE'))
            raise

    @staticmethod
    def _packet(op, args, until):
        remaining = until - time.monotonic()
        if remaining <= 0:
            raise SourceNotDispatched('DEADLINE_EXCEEDED')
        return {'v': 1, 'id': uuid.uuid4().hex, 'op': op, 'args': args,
                'expires_ms': int((time.time() + remaining) * 1000)}

    @staticmethod
    def _result(reply, ident, op=None):
        if not isinstance(reply, dict) or reply.get('v') != 1 or reply.get('id') != ident:
            raise ValueError('QMT source reply identity mismatch')
        if 'error' in reply:
            if op in _TRADE_OPS and reply['error'] == 'TRADE_EXPIRED_BEFORE_DISPATCH':
                raise SourceNotDispatched('DEADLINE_EXCEEDED')
            raise SourceError(reply['error'])
        if 'result' not in reply:
            raise ValueError('QMT source reply missing result')
        return reply['result']

    def _request(self, session, op, args, deadline, exchange_deadline=None):
        time_limit = time.monotonic() + self.settings['io_seconds']
        until = min(deadline, time_limit)
        packet = self._packet(op, args, until)
        # 隔离回读时仍受原业务 deadline 约束；发出的帧须收完，其他调用才能复用会话。
        wire_until = until if exchange_deadline is None else min(exchange_deadline, time_limit)
        if op in _TRADE_OPS:
            session.send(packet, until)
            # 已发出的交易帧可在业务截止后短暂回收明确未调用的证明，发送和 SDK 准入仍受原截止约束。
            tick_seconds = self.settings['profile'].get('agent_tick_ms', 100) / 1000
            wire_until = until + min(2 * tick_seconds, 1.0)
            return self._result(session.receive(wire_until), packet['id'], op)
        # 历史读的业务期限仍写入 expires_ms。开始传输后按独立的 I/O 期限收完整帧，
        # 否则一次排队后只剩几毫秒的读请求就会使同代的其他请求全部断开。
        if op in HISTORY_OPS:
            wire_until = time_limit
        session.send(packet, wire_until)
        return self._result(session.receive(wire_until), packet['id'])

    def _quote_window(self, session, op, args, deadline, poll):
        until = min(deadline, time.monotonic() + self.settings['io_seconds'])
        try:
            packet = self._packet(op, args, until)
            session.send(packet, until)
            for index in range(args['reply_slots']):
                reply = session.receive(until)
                if (not isinstance(reply, dict) or type(reply.get('quote_index')) is not int
                        or reply['quote_index'] != index or type(reply.get('quote_more')) is not bool
                        or reply['quote_more'] and ('error' in reply or index+1 == args['reply_slots'])):
                    raise ValueError('invalid quote window sequence')
                result = self._result(reply, packet['id'])
                try:
                    ticks = quote_rows(result, 'collection' in self.settings['profile'])
                except SourceError as exc:
                    poll.set_exception(exc)
                    # 后续帧可能已经入环。坏包必须结束本代，不能留给下一请求。
                    raise ValueError('invalid quote body') from exc
                if (len(ticks) > args['count']
                        or reply['quote_more'] and len(ticks) != args['count']):
                    raise ValueError('invalid quote window batch')
                poll.replies.put(ticks)
                if not reply['quote_more']:
                    poll.set_result(None)
                    return
        except SourceError as exc:
            poll.set_exception(exc)

    def _read_window(self, session, group):
        """一次下送，按源执行次序独立收帧；先到的回复立即交付相应调用者。"""
        time_limit = time.monotonic() + self.settings['io_seconds']
        requests = []
        waiting = []
        for op, args, deadline, future in group:
            try:
                packet = self._packet(op, args, min(deadline, time_limit))
            except SourceError as exc:
                future.set_exception(exc)
                continue
            requests.append(packet)
            waiting.append((deadline, future))
        if not requests:
            return
        window = requests[0] if len(requests) == 1 else {
            'v': 1, 'id': uuid.uuid4().hex, 'op': 'ReadWindow', 'args': {'requests': requests},
            'expires_ms': max(req['expires_ms'] for req in requests),
        }
        until = min(max(deadline for deadline, _ in waiting), time_limit)
        if len(requests) > 1 and len(canonical(window)) + 1024 > self.settings['max_frame']:
            # 各笔本来合法但合帧超预算时逐笔读取；发送前降级，不会重派。
            for req, (deadline, future) in zip(requests, waiting):
                self._single(session, req['op'], req['args'], deadline, future, exchange_deadline=until)
            return
        if requests[0]['op'] in HISTORY_WINDOW_OPS:
            until = time_limit
        session.send(window, until)
        for req, (deadline, future) in zip(requests, waiting):
            try:
                result = self._result(session.receive(until), req['id'])
                if deadline <= time.monotonic():
                    raise SourceError('DEADLINE_EXCEEDED')
            except SourceError as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)

    def _single(self, session, op, args, deadline, future, exchange_deadline=None):
        try:
            result = self._request(session, op, args, deadline, exchange_deadline)
            if op == 'SetSymbols':
                self._quotes_active = bool(args.get('codes') or args.get('markets'))
            if op not in _TRADE_OPS and deadline <= time.monotonic():
                raise SourceError('DEADLINE_EXCEEDED')
            if op == 'GetSnapshot':
                _snapshot_rows(result, set(args['codes']))
            if future is not None:
                future.set_result(result)
        except SourceError as exc:
            if future is not None:
                future.set_exception(exc)

    def _snapshots(self, session, group):
        symbols = set().union(*(item[1]['codes'] for item in group))
        group_deadline = max(i[2] for i in group)
        try:
            # 等待者沿各自 deadline 超时；较短的一笔不能截断其他调用的源读取。
            result = self._request(session, 'GetSnapshot', {'codes': sorted(symbols)}, group_deadline)
            quotes, missing = _snapshot_rows(result, symbols)
        except SourceError as exc:
            if exc.code in ('DATA_LOSS', 'RESOURCE_EXHAUSTED', 'INVALID_ARGUMENT', 'UNAVAILABLE') and not self.stop.is_set():
                # Agent 已明确回复；仅只读快照按各自证券和原截止时间回读，隔离坏数据与超帧。
                for item in group:
                    self._single(session, *item, exchange_deadline=group_deadline)
            else:
                for _, _, _, target in group:
                    target.set_exception(SourceError(exc.code))
            return
        for _, args, deadline, target in group:
            if deadline <= time.monotonic():
                target.set_exception(SourceError('DEADLINE_EXCEEDED'))
            else:
                selected = args['codes']
                target.set_result({'ticks': [quotes[c] for c in selected if c in quotes],
                                   'unavailable': [missing[c] for c in selected if c in missing]})


def transport_args(settings):
    return dict(route=settings["route"], secret=bytes.fromhex(settings["secret_hex"]),
                max_frame=settings["max_frame"], profile=settings["profile"],
                transport=settings["transport"])
