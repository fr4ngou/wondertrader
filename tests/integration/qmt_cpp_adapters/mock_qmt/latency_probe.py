"""仅在跨进程模拟基准启用，使用同一 Windows 性能计数器关联生产请求 UUID。"""
from collections import defaultdict
from contextlib import ExitStack
import json
import math
from pathlib import Path
import sqlite3
import threading
from time import perf_counter_ns as clock
from unittest.mock import patch


AGENT_FILE = 'mock-agent-latency.json'
REQUEST_SEGMENTS = ('queue_wait', 'send_to_agent', 'agent_window_wait', 'agent_process',
                    'agent_send_retry_wait', 'reply_to_proxy')
LOCAL_SEGMENTS = ('trade_lock_wait', 'sqlite_commit', 'tick_to_poll', 'quote_next_frame')


def packet_requests(packet):
    """只计实际传输的业务包；一个 ReadWindow 的每个子请求各有一条回复。"""
    return packet['args']['requests'] if packet['op'] == 'ReadWindow' else (packet,)


def frame_key(ident, index):
    return ident if index == 0 else '%s:%d' % (ident, index)


def distribution(samples):
    """毫秒、最近秩百分位；没有实际动作时只报告 n=0。"""
    values = sorted(samples)
    if not values:
        return {'n': 0}
    return dict(n=len(values), **{
        'p%d_ms' % p: round(values[math.ceil(len(values) * p / 100) - 1] / 1e6, 4)
        for p in (50, 95, 99)
    })


class _ModuleView:
    """只替换交易模块自己的依赖引用，保留同进程其他模块的原始行为。"""
    def __init__(self, module, **overrides):
        self._module = module
        self.__dict__.update(overrides)

    def __getattr__(self, name):
        return getattr(self._module, name)


class Probe:
    """在启动模拟 Proxy 前进入；Agent flush 且子进程 join 后读取 summary。"""

    def __init__(self, work, channel):
        self.work = Path(work)
        self.channel = channel
        self._patches = ExitStack()
        self._local = threading.local()
        self._phase = None
        self._samples = {}
        self._requests = {}
        self._wire = defaultdict(lambda: dict(request_frames=0, response_frames=0, windows=0, max_window=0,
                                              quote_requests=0, quote_response_frames=0, max_quote_frames=0,
                                              multi_quote_requests=0))
        self._fifo = defaultdict(lambda: defaultdict(list))  # 按阶段和原逻辑操作计每个 Future 的排队时间。

    def phase(self, name):
        """切换负载；传 None 结束计量。SHM 请求归属由进入 FIFO 时的负载决定。"""
        if name is not None:
            self._samples.setdefault(name, defaultdict(list))
        self._phase = name

    def __enter__(self):
        from guanheng_qmt_shm_agent.protocol import Session
        from proxy import trades

        queue = self.channel.pending
        enqueue, dequeue = queue._put, queue._get
        session_send, session_receive = Session.send, Session.receive
        exchange = self.channel._exchange

        def put(item):
            item[-1]._benchmark_enqueued = (self._phase, clock())
            return enqueue(item)

        def get():
            item = dequeue()
            phase, timestamp = item[-1]._benchmark_enqueued
            if phase is not None:
                self._fifo[phase][item[0]].append(clock() - timestamp)
                if getattr(self._local, 'pending', None) is None:
                    self._local.pending = phase
            return item

        def start_exchange(session):
            self._local.pending = None
            return exchange(session)

        def send(session, packet, deadline):
            if threading.current_thread() is self.channel.worker:
                pending = getattr(self._local, 'pending', None)
                if pending is not None:
                    children = packet_requests(packet)
                    sent = clock()
                    for child in children:
                        if child['id'] in self._requests:
                            raise RuntimeError('duplicate measured source request identity')
                        self._requests[child['id']] = [pending, child['op'], sent, [], False]
                        if child['op'] == 'PollQuotes':
                            self._wire[pending]['quote_requests'] += 1
                    self._wire[pending]['request_frames'] += 1
                    if packet['op'] == 'ReadWindow':
                        self._wire[pending]['windows'] += 1
                        self._wire[pending]['max_window'] = max(self._wire[pending]['max_window'], len(children))
            return session_send(session, packet, deadline)

        def receive(session, deadline):
            reply = session_receive(session, deadline)
            end = clock()
            if threading.current_thread() is self.channel.worker:
                row = self._requests.get(reply.get('id'))
                if row is not None:
                    phase, op, _, arrivals, closed = row
                    index, more = reply.get('quote_index', 0), reply.get('quote_more', False)
                    if (closed or type(index) is not int or type(more) is not bool or index != len(arrivals)
                            or (('quote_more' in reply or 'quote_index' in reply) and
                                (op != 'PollQuotes' or not {'quote_more','quote_index'} <= reply.keys()))):
                        raise RuntimeError('unexpected measured source frame sequence')
                    row[-1] = not more
                    arrivals.append(end)
                    wire = self._wire[phase]
                    wire['response_frames'] += 1
                    if op == 'PollQuotes':
                        wire['quote_response_frames'] += 1
                        wire['max_quote_frames'] = max(wire['max_quote_frames'], len(arrivals))
                        if index == 1:
                            wire['multi_quote_requests'] += 1
            return reply

        def record(phase, segment, start, end):
            if phase is not None:
                self._samples[phase][segment].append(end-start)

        probe = self

        class TradeLock:
            def __init__(self):
                self.lock = threading.RLock()
                self.release = self.lock.release
                self._release_save = self.lock._release_save
                self._is_owned = self.lock._is_owned

            def acquire(self, *args, **kwargs):
                phase, start = probe._phase, clock()
                acquired = self.lock.acquire(*args, **kwargs)
                if acquired:
                    record(phase, 'trade_lock_wait', start, clock())
                return acquired

            def _acquire_restore(self, state):
                # Condition.wait 的信号等待已结束；仅计重新拿到原递归锁的耗时。
                phase, start = probe._phase, clock()
                self.lock._acquire_restore(state)
                record(phase, 'trade_lock_wait', start, clock())

            def __enter__(self):
                self.acquire()
                return self

            def __exit__(self, *args):
                self.lock.release()

        class TradeConnection(sqlite3.Connection):
            def __exit__(self, kind, exc, tb):
                # SQLite connection.__exit__ commits implicitly; read-only and rollback exits are excluded.
                if kind is not None or not self.in_transaction:
                    return super().__exit__(kind, exc, tb)
                phase, start = probe._phase, clock()
                result = super().__exit__(kind, exc, tb)
                end = clock()
                record(phase, 'sqlite_commit', start, end)
                if phase == 'reports':
                    from report_workload import journal_committed
                    journal_committed(end)
                return result

        def connect(database, *args, **kwargs):
            if Path(database) == self.work / 'trade.sqlite3':
                kwargs['factory'] = TradeConnection
            return sqlite3.connect(database, *args, **kwargs)

        with ExitStack() as setup:
            for obj, name, replacement in (
                    (queue, '_put', put), (queue, '_get', get), (self.channel, '_exchange', start_exchange),
                    (Session, 'send', send), (Session, 'receive', receive),
                    (trades, 'threading', _ModuleView(threading, RLock=TradeLock)),
                    (trades, 'sqlite3', _ModuleView(sqlite3, connect=connect))):
                setup.enter_context(patch.object(obj, name, replacement))
            self._patches = setup.pop_all()
        return self

    def __exit__(self, *args):
        self.phase(None)
        self._patches.close()

    def summary(self):
        agent = json.loads((self.work / AGENT_FILE).read_bytes())
        result = {}
        for phase, local in self._samples.items():
            stages = defaultdict(list)
            for key in LOCAL_SEGMENTS:
                stages[key].extend(local.get(key, []))
            by_op = defaultdict(lambda: defaultdict(list))
            unmatched = 0
            for op, values in self._fifo[phase].items():
                stages['queue_wait'].extend(values)
                by_op[op]['queue_wait'].extend(values)
            for ident, (name, op, sent, arrivals, closed) in self._requests.items():
                if phase != name:
                    continue
                if not closed:
                    unmatched += 1
                for index, returned in enumerate(arrivals):
                    row = agent.get(frame_key(ident, index))
                    if row is None or row[2] is None or row[3] is None:
                        unmatched += 1
                        break
                    received, started, replying, accepted, ticks = row
                    if index == 0:
                        elapsed = dict(send_to_agent=received-sent, agent_window_wait=started-received,
                                       agent_process=replying-started)
                    else:
                        # 续帧沿用原请求；上一帧发布到本帧首次尝试之间含回调间隔和取下一批耗时。
                        elapsed = dict(quote_next_frame=replying-received)
                    elapsed.update(agent_send_retry_wait=accepted-replying, reply_to_proxy=returned-accepted)
                    if min(elapsed.values()) < 0:
                        raise RuntimeError('inconsistent cross-process performance clock or request identity')
                    for key, value in elapsed.items():
                        stages[key].append(value)
                        by_op[op][key].append(value)
                    stages['tick_to_poll'].extend(ticks)
            result[phase] = {
                'segments': {key: distribution(stages[key]) for key in REQUEST_SEGMENTS + LOCAL_SEGMENTS},
                'by_operation': {op: {key: distribution(vals) for key, vals in fields.items()}
                                 for op, fields in by_op.items()},
                'unmatched_sent_requests': unmatched,
                'wire': dict(self._wire[phase]),
            }
        return result


def attach_agent(ns, terminal, work):
    """在模拟 Agent 首次 agent_tick 前安装。flush 仅在退出时写时间戳，不记录业务载荷。"""
    if ns.get('_link') is not None:
        raise RuntimeError('install probe before the first agent connection')
    rows = {}
    ticks = {}
    previous = ns['SourceConnection']
    publish = terminal.push_tick
    operations = {}
    dispatch = ns.get('_dispatch')

    def timed_dispatch(req):
        first = rows.get(req['id'])
        if first is not None and first[2] is None:
            first[1] = clock()
        return dispatch(req)

    def push_tick():
        start = clock()
        publish()
        for code, _ in terminal.handles.values():
            ticks[(code, terminal.tick['time'])] = start

    class TimedConnection(previous):
        def receive(self, credit):
            request = super().receive(credit)
            received = clock()
            for child in packet_requests(request):
                ident = child['id']
                if ident in rows:
                    raise RuntimeError('duplicate terminal request identity')
                rows[ident] = [received, received, None, None, []]
                operations[ident] = child['op']
            return request

        def send(self, reply, credit, **kwargs):
            ident, index = reply['id'], reply.get('quote_index', 0)
            key = frame_key(ident, index)
            if index and key not in rows:
                previous_attempt = rows[frame_key(ident, index-1)][3]
                if previous_attempt is None:
                    raise RuntimeError('quote continuation before preceding frame was published')
                rows[key] = [previous_attempt, previous_attempt, None, None, []]
            row = rows.get(key)
            attempt = clock()
            if row is not None and row[2] is None:
                row[2] = attempt
                # 每个证券每次推送只有一条记录；首轮尝试回复时已完成 PollQuotes 出队。
                # GetSnapshot 也含 ticks，但快照不消费行情队列。
                if operations[reply['id']] == 'PollQuotes':
                    for tick in reply.get('result', {}).get('ticks', ()):
                        key = (tick['instrument']['stock_code'], tick['time_ms'])
                        emitted = ticks.pop(key, None)
                        if emitted is not None:
                            row[4].append(attempt - emitted)
            result = super().send(reply, credit, **kwargs)
            if row is not None:
                # 对成功写槽记录进入 send 的时刻，避免跨进程接收快于 Python send 返回。
                row[3] = attempt
            return result

    terminal.push_tick = push_tick
    ns['SourceConnection'] = TimedConnection
    if dispatch is not None:
        ns['_dispatch'] = timed_dispatch

    def flush():
        terminal.push_tick = publish
        ns['SourceConnection'] = previous
        if dispatch is not None:
            ns['_dispatch'] = dispatch
        (Path(work) / AGENT_FILE).write_text(json.dumps(rows), encoding='utf-8')

    return flush
