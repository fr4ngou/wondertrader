"""一个 Proxy 行情源服务多个已认证实例；修订、游标和断流租期按逻辑订阅隔离。"""
from collections import deque
from dataclasses import dataclass, field
import re
import secrets
import sqlite3
import threading
import time
import uuid
from pathlib import Path

import grpc
from google.protobuf.empty_pb2 import Empty
from google.protobuf.json_format import ParseDict, ParseError
from qmt.proxy.v1 import market_pb2 as market

from proxy.collection_profile import STOCK_OR_ETF
from proxy.services import check, rpc
from proxy.polling import AdaptivePoll
from shm.channel import SourceError, SourceQueueFull


@dataclass
class SubscriptionState:
    revision: int                 # 当前已生效的客户端修订。
    symbols: frozenset            # 证券代码或市场名，两种值域互斥。
    stale_at: float               # 无活动读取流时的单调回收时刻。
    watchers: int = 0             # 当前修订的在读流数。
    generation: bytes = field(default_factory=lambda: secrets.token_bytes(16))  # 续读代次。
    sequence: int = 0             # 本订阅增量批次序号。
    log: deque = field(default_factory=deque)   # 有界的内存重放记录。
    started: bool = False          # 本次全推订阅是否已有消费者读取。


def subscription_key(handle, principal):
    try:
        ident = uuid.UUID(handle.subscription_id)
        client = uuid.UUID(handle.client_id)
    except ValueError:
        raise SourceError('INVALID_ARGUMENT')
    check(str(ident) == handle.subscription_id and str(client) == handle.client_id and
          client.version == 4 and handle.revision > 0)
    check(handle.client_id == principal['client_id'], 'PERMISSION_DENIED')
    return handle.client_id, handle.subscription_id


_STOCK_CODE = re.compile(r'[0-9]{6}\.(?:SH|SZ)')


_MARKETS = frozenset(('SH', 'SZ'))


def codes(items):
    result = [i.stock_code for i in items]
    check(result and len(set(result)) == len(result) and all(_STOCK_CODE.fullmatch(c) for c in result))
    return frozenset(result)


def _capture_batch(rows):
    # Agent 已经输出 proto 字段名和数值。构造器会把布尔值当作整数，
    # 还会把空字符串或空字典当作空 repeated 字段，须保留旧解析器的拒绝语义。
    for row in rows:
        check(isinstance(row, dict), 'DATA_LOSS')
        for field in ('time_ms', 'trading_day', 'volume', 'source_stock_status'):
            check(type(row.get(field)) is not bool, 'DATA_LOSS')
        for key in ('bids', 'asks'):
            if key not in row:
                continue
            side = row[key]
            check(isinstance(side, dict), 'DATA_LOSS')
            levels = side.get('levels', [])
            check(isinstance(levels, list), 'DATA_LOSS')
            for level in levels:
                check(isinstance(level, dict) and type(level.get('quantity')) is not bool, 'DATA_LOSS')
    return market.TickBatch(ticks=rows)


def _source_quotes(payload, message_type, *, capture=False):
    """发布前仅转换一次。订阅日志复用已解析的 Tick，读者无需重新解析源 JSON。"""
    check(isinstance(payload, dict) and isinstance(payload.get('ticks'), list), 'DATA_LOSS')
    try:
        result = _capture_batch(payload['ticks']) if capture else ParseDict(payload, message_type())
    except (ParseError, TypeError, ValueError, OverflowError, AttributeError, KeyError):
        raise SourceError('DATA_LOSS') from None
    check(all(t.time_ms > 0 and _STOCK_CODE.fullmatch(t.instrument.stock_code) for t in result.ticks), 'DATA_LOSS')
    return result


# 源回调轮询的帧大小、保留批次和心跳时间按每个部署配置覆盖。
DEFAULTS = dict(reconnect_grace=120, heartbeat_seconds=5, quote_poll_seconds=.15,
                quote_retention_batches=512, quote_poll_count=128)


class _OrderedSourceLock:
    """按到达顺序串行化行情源操作，让连续满批补读排在已等候的订阅和基线之后。"""
    def __init__(self):
        self.condition = threading.Condition()
        self.waiters = deque()              # 队首持有源访问权，后续按进入次序等待。

    def __enter__(self):
        turn = object()
        with self.condition:
            self.waiters.append(turn)
            try:
                self.condition.wait_for(lambda: self.waiters[0] is turn)
            except BaseException:
                self.waiters.remove(turn)
                self.condition.notify_all()
                raise

    def __exit__(self, *_):
        with self.condition:
            self.waiters.popleft()
            if self.waiters:
                self.condition.notify_all()


class MarketServices:
    def init_market(self):
        self.lock = threading.Condition()
        # 所有源订阅增退、轮询、快照在同一序列上执行。流等待在条件变量上释放锁。
        self.source_lock = _OrderedSourceLock()
        self.subscriptions = {}
        pair_dir = getattr(self, 'pair_directory', None)
        self.closed = sqlite3.connect(Path(pair_dir)/'closed-subscriptions.sqlite3' if pair_dir else '',
                                      check_same_thread=False)
        # 已关闭的 UUID 在同一配对内永久生效；按复合主键查磁盘，不在内存保留历史句柄。
        self.closed.execute('CREATE TABLE IF NOT EXISTS closed (client TEXT, id TEXT, revision TEXT NOT NULL, '
                            'PRIMARY KEY(client,id)) WITHOUT ROWID')
        self.stop_market = threading.Event()
        self.poll_revision = 0           # 已生效的订阅增删修订；流通知与行情写入不会推进它。
        self.applied = None
        self.source_generation = None
        self.dirty = False
        self.quote_thread = threading.Thread(target=self.maintain_market, name='proxy-quotes')
        self.quote_thread.start()

    def close_market(self):
        self.stop_market.set()
        with self.lock:
            self.lock.notify_all()
        self.quote_thread.join()
        with self.lock:
            self.closed.close()

    def _wake_market_readers(self):
        with self.lock:
            self.lock.notify_all()

    def _remember_close(self, key, revision):
        with self.closed:
            self.closed.execute('INSERT OR IGNORE INTO closed VALUES(?,?,?)', (*key,str(revision)))
            row = self.closed.execute('SELECT revision FROM closed WHERE client=? AND id=?',key).fetchone()
            check(row[0] == str(revision), 'FAILED_PRECONDITION')

    def union(self, key=None, replacement=None):
        sets = [v.symbols for k,v in self.subscriptions.items() if k != key]
        sets.append(getattr(self, 'paper_symbols', frozenset()))
        if replacement:
            sets.append(replacement)
        return frozenset().union(*sets)

    def apply(self, selection, deadline):
        version = self.channel.generation
        if self.source_generation is not None and version != self.source_generation:
            self.invalidate()
        self.source_generation = version
        if self.dirty or self.applied != (version, selection):
            self.dirty = True
            # 多个独立订阅合并后可同时包含市场和自选证券。
            markets = selection & _MARKETS
            args = {'codes': sorted(selection - markets)}
            if markets:
                args['markets'] = sorted(markets)
            reply = self.channel.call('SetSymbols', args, deadline)
            if markets:
                # 旧 Agent 会忽略 markets，将空 codes 当作退订。
                check(reply == {'markets': args['markets']}, 'FAILED_PRECONDITION')
            self.applied = (version, selection)
            self.dirty = False

    @rpc
    def GetSnapshot(self, req, ctx, principal):
        check(getattr(self, 'collection_symbols', None) is None, 'PERMISSION_DENIED')
        selected = codes(req.instruments)
        ans = self.channel.call('GetSnapshot', {'codes':sorted(selected)}, self.deadline(ctx))
        return _source_quotes(ans, market.SnapshotResult)

    @rpc
    def SetSubscription(self, req, ctx, principal):
        sub = req.subscription
        key = subscription_key(sub,principal)
        scope = getattr(self, 'collection_symbols', None)
        if req.markets:
            selected = frozenset(req.markets)
            check(not req.instruments and len(selected) == len(req.markets) and selected <= _MARKETS)
            check(scope == frozenset(), 'PERMISSION_DENIED')
        else:
            selected = codes(req.instruments)
            if scope is not None:
                if scope:
                    check(selected == scope, 'PERMISSION_DENIED')
                self.authorize_collection(selected, self.deadline(ctx))
        with self.source_lock:
            with self.lock:
                check(not self.stop_market.is_set(), 'UNAVAILABLE')
                old = self.subscriptions.get(key)
                check(not self.closed.execute('SELECT 1 FROM closed WHERE client=? AND id=?',key).fetchone(),
                      'FAILED_PRECONDITION')
                if old and old.revision == sub.revision:
                    check(old.symbols == selected, 'ALREADY_EXISTS')
                    return sub
                check(sub.revision == (old.revision + 1 if old else 1), 'FAILED_PRECONDITION')
                selection = self.union(key, selected)
            self.apply(selection, self.deadline(ctx))
            with self.lock:
                self.subscriptions[key] = SubscriptionState(sub.revision, selected, time.monotonic()+self.cfg['reconnect_grace'])
                self.poll_revision += 1
                self.lock.notify_all()
        return sub

    @rpc
    def CloseSubscription(self, sub, ctx, principal):
        key = subscription_key(sub,principal)
        with self.source_lock:
            with self.lock:
                check(not self.stop_market.is_set(), 'UNAVAILABLE')
                old = self.subscriptions.get(key)
                if old is None:
                    # 关闭可先于已发出的 Set 抵达；保存版本，使迟到的创建不会恢复订阅。
                    self._remember_close(key,sub.revision)
                    return Empty()
                check(old.revision == sub.revision,'FAILED_PRECONDITION')
                selection = self.union(key)
            self.apply(selection,self.deadline(ctx))
            with self.lock:
                self._remember_close(key,old.revision)
                del self.subscriptions[key]
                self.poll_revision += 1
                self.lock.notify_all()
        return Empty()

    def invalidate(self):
        with self.lock:
            for state in self.subscriptions.values():
                state.log.clear()
                state.sequence = 0
                state.generation = secrets.token_bytes(16)
            self.lock.notify_all()

    def _append_update(self, state, batch):
        state.sequence += 1
        state.log.append((state.sequence, batch))
        while len(state.log) > self.cfg['quote_retention_batches']:
            state.log.popleft()

    def _wait_for_poll(self, deadline, revision):
        with self.lock:
            self.lock.wait_for(lambda: self.stop_market.is_set() or self.poll_revision != revision,
                               timeout=max(0, deadline - time.monotonic()))
            return not self.stop_market.is_set()

    def maintain_market(self):
        cadence = AdaptivePoll(self.cfg['quote_poll_seconds'])
        next_poll = time.monotonic() + cadence.maximum
        revision = 0
        while self._wait_for_poll(next_poll, revision):
            with self.source_lock:
                if self.stop_market.is_set():
                    return
                # 已取得源访问权，之前所有订阅变化都计入本轮，后续新增的变化唤醒下一轮。
                revision = self.poll_revision
                started = time.monotonic()
                try:
                    active, full = self.poll_quotes()
                    # 读取时间计入轮询间隔。满批先交还 source_lock，再按 FIFO 续取。
                    next_poll = started + cadence.after(active, backlog=full)
                except SourceQueueFull:
                    # 此次未进入通道；源没有取走行情，原游标仍有效。
                    next_poll = time.monotonic() + cadence.reset()
                except SourceError as error:
                    if error.code == 'CAPTURE_ROW_GAP' and getattr(self, 'collection_symbols', None) is not None:
                        with self.lock:
                            for state in self.subscriptions.values():
                                self._append_update(state, None)
                            self.lock.notify_all()
                    else:
                        if self.applied is not None:
                            self.invalidate()
                        self.applied = None
                    next_poll = time.monotonic() + cadence.reset()

    def poll_quotes(self):
        if getattr(self, 'paper_symbols', ()) and time.time() >= self.paper_expiry:
            self.expire_paper()
        with self.lock:
            now = time.monotonic()
            for key, state in list(self.subscriptions.items()):
                if not state.watchers and state.stale_at < now:
                    del self.subscriptions[key]
                    self.lock.notify_all()
            selected = self.union()
        if not selected and not self.dirty and (not self.applied or not self.applied[1]):
            return False, False
        deadline = time.monotonic() + self.cfg['rpc_timeout_seconds']
        self.apply(selected, deadline)
        if not selected:
            return False, False
        count = self.cfg['quote_poll_count']
        active = full = False
        for rows in self._source_batches(count, deadline):
            check(isinstance(rows, list) and len(rows) <= count, 'DATA_LOSS')
            full = len(rows) == count
            if not rows:
                continue
            active = True
            ticks = _source_quotes({'ticks': rows}, market.TickBatch,
                                   capture=self.collection_symbols is not None).ticks
            if getattr(self, 'paper_symbols', ()):
                self.match_paper(ticks)
            with self.lock:
                for state in self.subscriptions.values():
                    if state.symbols & _MARKETS:
                        batch = [t for t in ticks if t.instrument.stock_code[-2:] in state.symbols
                                 and STOCK_OR_ETF.fullmatch(t.instrument.stock_code)]
                    else:
                        batch = [t for t in ticks if t.instrument.stock_code in state.symbols]
                    if batch:
                        self._append_update(state, batch)
                self.lock.notify_all()
        return active, full

    def _source_batches(self, count, deadline):
        stream = getattr(self.channel, 'quote_batches', None)
        try:
            if stream:
                yield from stream(count, deadline)
            else:
                yield self.channel.call('PollQuotes', dict(count=count), deadline)['ticks']
        except (KeyError, TypeError):
            # 旧单帧连接在提取 ticks 时就可能发现错误，沿同一游标失效流程恢复。
            raise SourceError('DATA_LOSS') from None

    def WatchTicks(self, req, ctx):
        state = None
        registered = False
        try:
            key = subscription_key(req.subscription,self.principal(ctx))
            add_callback = getattr(ctx, 'add_callback', None)
            if add_callback and not add_callback(self._wake_market_readers):
                return
            with self.source_lock:
                with self.lock:
                    state = self.subscriptions.get(key)
                    check(state is not None,'NOT_FOUND')
                    check(req.subscription.revision == state.revision,'FAILED_PRECONDITION')
                    generation = state.generation
                    seq = state.sequence
                    if req.after_cursor:
                        check(len(req.after_cursor) == 24 and req.after_cursor[:16] == generation,'OUT_OF_RANGE')
                        seq = int.from_bytes(req.after_cursor[16:],'big')
                        check(seq <= state.sequence,'OUT_OF_RANGE')
                    collection = getattr(self, 'collection_symbols', None) is not None
                    if collection and not req.after_cursor and not state.started and state.log:
                        seq = state.log[0][0] - 1
                        if seq:
                            # 首次读取前已有数据被挤掉。让采集器登记当天缺口。
                            state.started = True
                            raise SourceError('OUT_OF_RANGE')
                    state.started = True
                    state.watchers += 1
                    registered = True
                    self.activity.record(key[0], stream_delta=1)
                if not req.after_cursor and not collection:
                    snap = self.channel.call('GetSnapshot',dict(codes=sorted(state.symbols)),self.deadline(ctx))
            # 同毫秒保留源顺序，基线前的陈旧缓存更新不能将快照回滚。
            floor = {}
            if not req.after_cursor:
                # 采集流使用空起点，快照只能校准计数，不能作为一笔盘中行情落盘。
                batch = market.TickBatch() if collection else _source_quotes(snap, market.TickBatch)
                floor = {tick.instrument.stock_code:tick.time_ms for tick in batch.ticks}
                batch.kind = market.QUOTE_BATCH_KIND_SNAPSHOT
                batch.snapshot_complete = True
                batch.cursor = generation + seq.to_bytes(8,'big')
                subscription_key(req.subscription,self.principal(ctx))
                if not collection:
                    self.activity.record(key[0], 'GetSnapshot')
                yield market.QuoteFrame(batch=batch)
            next_heartbeat = time.monotonic() + self.cfg['heartbeat_seconds']
            while ctx.is_active() and not self.stop_market.is_set():
                with self.lock:
                    if not ctx.is_active() or self.stop_market.is_set():
                        return
                    check(self.subscriptions.get(key) is state,'FAILED_PRECONDITION')
                    check(state.generation == generation,'OUT_OF_RANGE')
                    check(not state.log or seq >= state.log[0][0]-1,'OUT_OF_RANGE')
                    updates = [(i,b) for i,b in state.log if i > seq]
                    remaining = next_heartbeat - time.monotonic()
                    if not updates and remaining > 0:
                        self.lock.wait(timeout=remaining)
                        continue
                next_heartbeat = time.monotonic() + self.cfg['heartbeat_seconds']
                if not updates:
                    frame = market.QuoteFrame()
                    frame.heartbeat.proxy_time_ms = int(time.time()*1000)
                    subscription_key(req.subscription,self.principal(ctx))
                    self.activity.record(key[0])
                    yield frame
                for seq, values in updates:
                    subscription_key(req.subscription,self.principal(ctx))
                    frame = market.QuoteFrame()
                    frame.batch.kind = market.QUOTE_BATCH_KIND_INCREMENTAL
                    frame.batch.cursor = generation + seq.to_bytes(8,'big')
                    if values is None:
                        # 旧客户端仍按原有游标缺口流程处理，已交付的有效批次不受影响。
                        check(getattr(req, 'accept_capture_gaps', False), 'OUT_OF_RANGE')
                        frame.batch.capture_gap = True
                    else:
                        frame.batch.ticks.extend(t for t in values if t.time_ms >= floor.get(t.instrument.stock_code, 0))
                    self.activity.record(key[0], 'WatchTicks' if frame.batch.ticks else None)
                    yield frame
        except SourceError as err:
            ctx.abort(getattr(grpc.StatusCode,err.code),err.code)
        finally:
            if registered:
                self.activity.record(key[0], stream_delta=-1)
                with self.lock:
                    state.watchers -= 1
                    if not state.watchers:
                        state.stale_at = time.monotonic()+self.cfg['reconnect_grace']
