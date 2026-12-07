"""专用离线压测：模拟外部回报、真实 SDK 投递和持久游标复读，不调用命令 RPC。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
from pathlib import Path
import sqlite3
import threading
import time
from unittest.mock import patch
from uuid import uuid4

from latency_probe import distribution
from mock_terminal import BINDING, CODE, DAY, Terminal

clock = time.perf_counter_ns
_pending = threading.local()


def journal_committed(timestamp):
    """仅由压测 SQLite 探针在成功返回 commit 后及释放交易锁前调用。"""
    pending = getattr(_pending, 'events', None)
    if pending:
        for key, completed in pending:
            completed[key] = timestamp
        pending.clear()


def mock_order(terminal):
    return dict(m_strAccountID=terminal.account, m_strExchangeID='SH', m_strInstrumentID=CODE[:6],
                     m_nOffsetFlag=48, m_nOrderStatus=56, m_nOrderPriceType=50, m_dLimitPrice=2.1,
                     m_nVolumeTotalOriginal=100, m_nVolumeTraded=100, m_nVolumeTotal=0,
                     m_strInsertDate=str(DAY), m_strInsertTime='09:32:00')


def inject_cadence_report(run, seq, namespace, terminal):
    """奇偶序号逐条触发外部模拟委托和成交回调，返回紧邻回调入口的性能计数器。"""
    if not isinstance(terminal, Terminal) or terminal.account != 'simulated':
        raise ValueError('report injection requires the mock terminal')
    order = mock_order(terminal)
    ident = f'{run}.{(seq+1)//2}'
    order['m_strOrderSysID'] = ident
    if seq % 2:
        stamp = clock()
        namespace['order_callback'](terminal, order)
        terminal.orders.append(order)
    else:
        fill = dict(order, m_nVolume=100, m_dPrice=2.1, m_strTradeDate=str(DAY),
                    m_strTradeTime='09:32:00', m_strTradeID=ident+'.fill')
        stamp = clock()
        namespace['deal_callback'](terminal, fill)
        terminal.fills.append(fill)
    return stamp


def inject_report_burst(update, namespace, terminal):
    """消费父进程投递的一个突发消息；普通行情更新留给原有模拟器。"""
    if not isinstance(update, dict) or update.get('kind') != 'mock_report_burst':
        return False
    if not isinstance(terminal, Terminal) or terminal.account != 'simulated':
        raise ValueError('report injection requires the mock terminal')
    for index in range(update['pairs']):
        prefix = f"{update['run']}.{index}."
        order = mock_order(terminal)
        # 关联键携带同机性能计数器。委托号在对应成交中原样引用，成交号另记其回调时刻。
        order['m_strOrderSysID'] = prefix + str(clock())
        namespace['order_callback'](terminal, order)
        fill = dict(order, m_nVolume=100, m_dPrice=2.1, m_strTradeDate=str(DAY), m_strTradeTime='09:32:00')
        fill['m_strTradeID'] = prefix + str(clock())
        namespace['deal_callback'](terminal, fill)
        terminal.orders.append(order)
        terminal.fills.append(fill)
    return True


def run_report_burst(sdk, publish, work, *, pairs, readers, subscribers=2, require_commit_probe=False):
    """同步等所有只读流交付、验证 SQLite 内容并从中间游标重连，返回各段毫秒分位。"""
    from benchmark import ready_report_stream
    from proxy.trades import TradeServices
    from qmt.proxy.v1 import accounts_pb2 as accounts, reports_pb2 as reports

    if min(pairs, readers, subscribers) < 1:
        raise ValueError('positive report pairs, account readers and subscribers required')
    token = uuid4().hex
    expected = [('order' if i % 2 == 0 else 'fill', i // 2) for i in range(2*pairs)]
    delivery = [{} for _ in range(subscribers)]
    appended, committed, sources = {}, {}, {}
    stop = threading.Event()
    deadline = max(30, sdk.timeout * 3 + pairs / 32)
    req = accounts.AccountRequest(binding_id=BINDING)

    def key_for(kind, ident):
        run, index, stamp = ident.split('.')
        if run != token:
            raise ValueError('unexpected synthetic callback')
        return (kind, int(index)), int(stamp)

    original_append = TradeServices._append
    def mark_append(service, binding, data):
        kind = 'order' if 'order' in data else 'fill' if 'fill' in data else None
        if kind and binding == BINDING:
            ident = data[kind]['broker_order_id' if kind == 'order' else 'execution_id']
            if ident.startswith(token + '.'):
                key, stamp = key_for(kind, ident)
                sources[key], appended[key] = stamp, clock()
                if require_commit_probe:
                    if not hasattr(_pending, 'events'):
                        _pending.events = []
                    _pending.events.append((key, committed))
        return original_append(service, binding, data)

    def account_reader(ready):
        samples = []
        while not stop.is_set():
            begin = clock()
            result = sdk.accounts.GetAccount(req,timeout=sdk.timeout)
            if result.observation.binding_id != BINDING or result.total_assets != '1000':
                raise ValueError('unexpected mock account response')
            samples.append(clock() - begin)
            ready.set()
        return samples

    def event_key(event):
        kind = event.WhichOneof('report')
        if kind not in ('order','fill'):
            raise ValueError('unexpected source event kind')
        fact = getattr(event,kind)
        if not fact.broker_order_id.startswith(token+'.'):
            return None
        if (fact.instrument.stock_code != CODE or event.trading_day != DAY or event.HasField('command_id')
                or event.HasField('client_order_id') or not event.cursor):
            raise ValueError('external report identity or association mismatch')
        key, stamp = key_for(kind, fact.broker_order_id if kind=='order' else fact.execution_id)
        return key,stamp

    def consume(stream, wanted, arrivals):
        received = []
        for frame in stream:
            arrival = clock()
            if not frame.HasField('event'):
                continue
            result = event_key(frame.event)
            if result is None:
                continue
            key, _ = result
            if key != wanted[len(received)] or key in arrivals:
                raise ValueError('duplicate, missing or reordered event')
            arrivals[key] = arrival
            received.append(bytes(frame.event.cursor))
            if len(received)==len(wanted):
                return received
        raise RuntimeError('report stream ended before the full burst')

    def watch(**start):
        return sdk.reports.WatchTradeReports(reports.WatchTradeReportsRequest(binding_id=BINDING, **start),timeout=deadline)

    with ExitStack() as stack:
        stack.enter_context(patch.object(TradeServices, '_append', mark_append))
        workers = stack.enter_context(ThreadPoolExecutor(readers+subscribers))
        streams = []
        for _ in range(subscribers):
            stream = ready_report_stream(sdk, deadline)
            stack.callback(stream.cancel)
            streams.append(stream)
        stack.callback(stop.set)
        arriving = [workers.submit(consume,s,expected,seen) for s,seen in zip(streams,delivery)]
        ready = [threading.Event() for _ in range(readers)]
        accounts_jobs = [workers.submit(account_reader,event) for event in ready]
        for event, job in zip(ready, accounts_jobs):
            if not event.wait(sdk.timeout + 1):
                if job.done():
                    job.result()
                raise TimeoutError('account query warmup failed')
        emitted = clock()
        publish(dict(kind='mock_report_burst',run=token,pairs=pairs))
        cursors = [job.result(timeout=deadline) for job in arriving]
        finish = clock()
        stop.set()
        account_samples = [sample for job in accounts_jobs for sample in job.result(timeout=sdk.timeout+1)]
        for stream in streams:
            stream.cancel()
    if any(row != cursors[0] for row in cursors[1:]) or len(set(cursors[0])) != len(expected):
        raise ValueError('subscribers did not receive the same unique journal cursors')

    # 从另一个只读 SQLite 连接确认实际已提交的顺序、游标和零交易命令。
    uri = (Path(work)/'trade.sqlite3').resolve(strict=True).as_uri()+'?mode=ro'
    with ExitStack() as cleanup:
        db = sqlite3.connect(uri,uri=True)
        cleanup.callback(db.close)
        journal = []
        for cur,payload in db.execute('SELECT cursor,payload FROM events WHERE binding=? ORDER BY seq',(BINDING,)):
            event = json.loads(payload)
            kind = 'order' if 'order' in event else 'fill' if 'fill' in event else None
            if kind and event[kind]['broker_order_id'].startswith(token+'.'):
                ident = event[kind]['broker_order_id' if kind=='order' else 'execution_id']
                journal.append((key_for(kind,ident)[0],bytes(cur)))
        if journal != list(zip(expected,cursors[0])) or db.execute('SELECT count(*) FROM commands').fetchone()[0]:
            raise ValueError('committed journal mismatch or unexpected trade command')
    cut = max(1,len(expected)//2)
    stream = watch(after_cursor=cursors[0][cut-1])
    try:
        replay = consume(stream,expected[cut:],{})
    finally:
        stream.cancel()
    if replay != cursors[0][cut:]:
        raise ValueError('replayed suffix cursors differ')
    if set(expected)!=set(appended) or (require_commit_probe and set(committed)!=set(expected)):
        raise RuntimeError('missing callback-to-journal trace; enable --trace for commit timing')
    def dist(values):
        samples = list(values)
        if any(value < 0 for value in samples):
            raise ValueError('inconsistent cross-process performance clock')
        return distribution(samples)
    return dict(workload='reports',status='OK',account_readers=readers,subscribers=subscribers,
                committed=len(journal),replayed=len(replay),delivered=sum(map(len,delivery)),
                expected=len(expected)*subscribers,account_queries=len(account_samples),commands=0,
                missing=0,duplicate_or_out_of_order=0,seconds=round((finish-emitted)/1e9,4),segments={
                    'enqueue_to_agent_callback':dist(t-emitted for t in sources.values()),
                    'agent_callback_to_proxy_append':dist(appended[k]-sources[k] for k in expected),
                    'proxy_append_to_sqlite_commit':dist(t-appended[k] for k,t in committed.items()),
                    'sqlite_commit_to_sdk':dist(seen[k]-t for seen in delivery for k,t in committed.items()),
                    'agent_callback_to_sdk':dist(seen[k]-sources[k] for seen in delivery for k in expected),
                    'concurrent_account_read':dist(account_samples)})
