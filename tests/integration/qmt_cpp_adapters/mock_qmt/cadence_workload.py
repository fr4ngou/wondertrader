"""双采集器下测空闲后的首笔、稳态交付和空闲 CPU。只注入模拟源事实。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from queue import Queue
import random
import sqlite3
from contextlib import closing
import threading
import time

from benchmark import ready_report_stream
from latency_probe import distribution
from test_contract import CODE, DAY, market, uid

clock = time.perf_counter_ns
# 共享数组由模拟 Agent 写入；Proxy 侧只取快照，所有字段在同一锁下读取。
QUOTE, REPORT, EMPTY_STREAK, LAST_EMPTY_NS = range(4)


def run_cadence(sdk, publish, acknowledgments, counts, cpu, samples, rate, idle_seconds, seed, *, report_journal=None):
    steady_samples = max(64, rate * 5)
    expected = samples + steady_samples
    lifetime = max(120, idle_seconds + samples*2 + steady_samples/rate + 30)
    sub = market.Subscription(client_id=sdk.identity, subscription_id=uid(), revision=1)
    timed_reports = report_journal is not None
    cursors = []  # 接收顺序与只读查询的持久游标逐一核对。
    token = uid()
    arrivals, reports, errors = Queue(), Queue(), Queue()
    heartbeats = [0, 0]  # 行情、交易回报流已收的心跳帧。
    finished = threading.Event()

    def counters():
        with counts.get_lock():
            return counts[:]

    def sample():
        return clock(), time.process_time_ns(), cpu.value, counters(), list(heartbeats)

    def usage(before):
        now, process, agent, calls, beats = sample()
        seconds = (now - before[0]) / 1e9
        polls = [calls[i]-before[3][i] for i in (QUOTE, REPORT)]
        if min(polls) <= 0:
            raise RuntimeError('both source collectors must poll during the sample')
        return dict(seconds=round(seconds, 4), proxy_and_sdk_cpu_one_core_pct=round((process-before[1])/1e7/seconds, 3),
                    agent_cpu_one_core_pct=round((agent-before[2])/1e7/seconds, 3),
                    quote_polls=polls[0], report_polls=polls[1], quote_polls_per_second=round(polls[0]/seconds,3),
                    report_polls_per_second=round(polls[1]/seconds,3), quote_heartbeats=beats[0]-before[4][0],
                    report_heartbeats=beats[1]-before[4][1])

    def guarded(fn, *args):
        try:
            fn(*args)
            if not finished.is_set():
                raise RuntimeError('stream ended before cadence measurement finished')
        except Exception as exc:
            if not finished.is_set():
                errors.put(exc)

    def check():
        if not errors.empty():
            raise errors.get_nowait()

    def read_quotes(stream, first):
        tick, = first.ticks
        cursor = first.cursor
        seq = 0
        for frame in stream:
            arrived = clock()
            if frame.HasField('heartbeat'):
                heartbeats[0] += 1
                continue
            batch = frame.batch
            if (batch.kind != market.QUOTE_BATCH_KIND_INCREMENTAL or batch.cursor[:16] != cursor[:16] or
                    int.from_bytes(batch.cursor[16:], 'big') != int.from_bytes(cursor[16:], 'big') + 1):
                raise ValueError('unexpected quote batch cursor or reset')
            cursor = batch.cursor
            for row in batch.ticks:
                seq += 1
                if (seq > expected or row.instrument.stock_code != CODE or
                        row.time_ms != tick.time_ms + seq or row.volume != tick.volume + seq * 100):
                    raise ValueError('wrong, missing, duplicate, or reordered mock quote')
                arrivals.put((seq, arrived))

    def read_reports(stream):
        for frame in stream:
            arrived = clock()
            if frame.HasField('heartbeat'):
                heartbeats[1] += 1
                continue
            event = frame.event
            kind = event.WhichOneof('report')
            if kind not in ('order','fill'):
                raise ValueError('unexpected trade report')
            fact = getattr(event, kind)
            if timed_reports:
                seq = len(cursors) + 1
                ident = f'{token}.{(seq+1)//2}'
                if (kind != ('order' if seq % 2 else 'fill') or fact.broker_order_id != ident
                        or (kind == 'fill' and fact.execution_id != ident+'.fill')
                        or fact.instrument.stock_code != CODE or event.trading_day != DAY
                        or event.HasField('command_id') or event.HasField('client_order_id') or not event.cursor):
                    raise ValueError('unexpected external report, association or report sequence')
                cursors.append(bytes(event.cursor))
                arrivals.put((seq, arrived))
                continue
            if (not fact.broker_order_id.startswith(token+'.0.') or fact.instrument.stock_code != CODE or
                    event.trading_day != DAY or not event.cursor or event.HasField('command_id')):
                raise ValueError('unexpected external mock order/fill identity')
            reports.put((kind, bytes(event.cursor), fact.broker_order_id))

    def wait_quiet(after):
        until = time.monotonic() + sdk.timeout
        while time.monotonic() < until:
            check()
            state = counters()
            if state[EMPTY_STREAK] >= 4 and state[LAST_EMPTY_NS] >= after:
                return state[LAST_EMPTY_NS]
            time.sleep(.005)
        raise RuntimeError('did not observe four empty polls from the measured source')

    def sleep_until(target):
        time.sleep(max(0, (target-clock())/1e9))

    def send(seq):
        start = clock()
        publish(dict(kind='cadence_report' if timed_reports else 'cadence_tick', seq=seq, run=token))
        return start

    def collect(seq, sent):
        check()
        actual, injected, last_empty = acknowledgments.get(timeout=sdk.timeout)
        received, consumed = arrivals.get(timeout=sdk.timeout)
        if actual != seq or received != seq or not sent <= injected <= consumed:
            raise RuntimeError('unmatched injection/SDK consumption or inconsistent performance clocks')
        return injected-sent, consumed-injected, consumed-sent, injected-last_empty

    def summarize(rows):
        return dict(n=len(rows), enqueue_to_callback_ms=distribution([r[0] for r in rows]),
                    callback_to_sdk_ms=distribution([r[1] for r in rows]),
                    enqueue_to_sdk_ms=distribution([r[2] for r in rows]),
                    # 保留整数微秒原样本，允许跨 AB / BA 重复合并后计算分位数。
                    callback_to_sdk_samples_us=[round(r[1]/1000) for r in rows])

    with ExitStack() as stack:
        sdk.market.SetSubscription(market.SetSubscriptionRequest(subscription=sub,instruments=[{'stock_code':CODE}]),
                                   timeout=sdk.timeout)
        stack.callback(sdk.market.CloseSubscription, sub, timeout=sdk.timeout)
        pool = stack.enter_context(ThreadPoolExecutor(max_workers=2))
        quotes = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=sub), timeout=lifetime)
        stack.callback(quotes.cancel)
        baseline = next(quotes).batch
        if not baseline.snapshot_complete or [t.instrument.stock_code for t in baseline.ticks] != [CODE]:
            raise ValueError('missing quote baseline')
        trade = ready_report_stream(sdk, lifetime)
        stack.callback(trade.cancel)
        stack.callback(finished.set)
        pool.submit(guarded, read_quotes, quotes, baseline)
        pool.submit(guarded, read_reports, trade)
        wait_quiet(clock())
        before = sample()
        time.sleep(idle_seconds)
        idle = usage(before)
        check()
        if min(idle['quote_heartbeats'],idle['report_heartbeats']) < 1 or not arrivals.empty() or not reports.empty():
            raise RuntimeError('idle streams must have heartbeats and zero business events')
        rng = random.Random(seed)
        # 回报空闲轮询在上一轮 I/O 完成后计时，用实测周期覆盖整个相位。
        period_ns = (1e9 * idle['seconds'] / idle['report_polls']) if timed_reports else 150_000_000
        phases = [int((i+rng.random())/samples * period_ns) for i in range(samples)]
        rng.shuffle(phases)
        cold_rows = []
        before = sample()
        for seq, phase in enumerate(phases, 1):
            anchor = wait_quiet(clock())
            sleep_until(anchor+phase)
            cold_rows.append(collect(seq, send(seq)))
        cold = dict(usage(before), **summarize(cold_rows),
                    callback_since_last_empty_poll_ms=distribution([r[3] for r in cold_rows]),
                    requested_phase_us=[round(phase/1000) for phase in phases],
                    observed_phase_us=[round(r[3]/1000) for r in cold_rows])
        before = sample()
        starts = []
        for i in range(steady_samples):
            sleep_until(before[0] + int(i*1e9/rate))
            starts.append(send(samples+i+1))
        rows = [collect(samples+i+1, sent) for i,sent in enumerate(starts)]
        steady = dict(usage(before), **summarize(rows), offered_updates_per_second=rate)
        if timed_reports:
            with closing(sqlite3.connect(report_journal.resolve().as_uri()+'?mode=ro', uri=True)) as db:
                saved = [bytes(row[0]) for row in db.execute('SELECT cursor FROM events ORDER BY seq')]
                commands = db.execute('SELECT COUNT(*) FROM commands').fetchone()[0]
            if commands or len(set(cursors)) != expected or saved != cursors:
                raise ValueError('unexpected trading command, duplicate or mismatched journal cursor')
        else:
            # 在测量窗口外注入外部模拟回报；同一只读 SDK 流应按序接收委托、成交及不同的持久游标。
            publish(dict(kind='mock_report_burst', run=token, pairs=1))
            order, fill = (reports.get(timeout=sdk.timeout) for _ in range(2))
            if order[0]!='order' or fill[0]!='fill' or order[1]==fill[1] or order[2]!=fill[2]:
                raise RuntimeError('order/fill or report cursors do not match')
        check()
        if not reports.empty() or not arrivals.empty():
            raise RuntimeError('unexpected trailing report or quote')
    result = dict(workload='report_cadence' if timed_reports else 'cadence',status='OK',seed=seed,expected=expected,delivered=expected,
                verified_external_reports=expected if timed_reports else 2,idle=idle,first_after_quiet=cold,steady=steady)
    if timed_reports:
        result.update(commands=commands, verified_cursors=len(saved))
    return result
