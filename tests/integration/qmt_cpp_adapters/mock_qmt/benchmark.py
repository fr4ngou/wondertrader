"""从真实 SDK 测试本机 Mock 请求与推送。以完成的调用和交付的增量计量。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import json
import math
import platform
from threading import Event, Thread
import time

import grpc

from test_contract import MockQmt, accounts as acct, common, market, reports, BINDING, uid


def latency_ms(values):
    """最近秩百分位；样本来自实际完成的请求或收到的增量。"""
    ordered = sorted(values)
    if not ordered:
        return {}
    return {f'p{p}_ms': round(ordered[math.ceil(len(ordered)*p/100)-1] / 1e6, 3) for p in (50, 95, 99)}


def run_unary(sdk, samples, concurrency, symbols, *, rotate=False, spaced=False):
    groups = [[code] for code in symbols] if rotate else [symbols]
    requests = [market.GetSnapshotRequest(instruments=[{'stock_code': c} for c in group]) for group in groups]

    def snapshot(index):
        request = requests[index % len(requests)]
        if spaced:
            # 逐次请求间插入确定性、不与 100ms 时钟同相的间隔；不计入单笔时延。
            time.sleep(((index * 37 + 11) % 107) / 1000)
        start = time.perf_counter_ns()
        response = sdk.market.GetSnapshot(request, timeout=sdk.timeout)
        elapsed = time.perf_counter_ns() - start
        if ([tick.instrument.stock_code for tick in response.ticks] !=
                [item.stock_code for item in request.instruments] or response.unavailable):
            raise ValueError('incomplete snapshot')
        return elapsed, request.ByteSize() + response.ByteSize()

    with ThreadPoolExecutor(max_workers=concurrency) as workers:
        snapshot(0)
        start = time.perf_counter()
        completed = list(workers.map(snapshot, range(samples)))
        seconds = time.perf_counter() - start
    return dict(workload='snapshot', status='OK', requests=len(completed), symbols=len(groups[0]), concurrency=concurrency,
                seconds=round(seconds, 3), qps=round(samples/seconds, 2),
                ticks_per_second=round(samples*len(groups[0])/seconds, 2),
                protobuf_MB_per_second=round(sum(size for _,size in completed)/seconds/1e6, 4),
                **latency_ms([elapsed for elapsed,_ in completed]))


def run_account_reads(sdk, samples, concurrency, workload):
    """逐条核对独立读请求。证券轮换代码，使错误地分配别的请求回包可见。"""
    request = acct.AccountRequest(binding_id=BINDING)

    def read(index):
        start = time.perf_counter_ns()
        if workload != 'account_burst' and index % 2:
            code = f'{500000 + index % 100000:06d}.SH'
            result = sdk.reference.GetInstrument(common.Instrument(stock_code=code), timeout=sdk.timeout)
            if result.instrument.stock_code != code or result.price_tick != '0.001':
                raise RuntimeError('instrument response routed to wrong caller')
        else:
            result = sdk.accounts.GetAccount(request, timeout=sdk.timeout)
            if (result.observation.binding_id, result.total_assets, result.available_cash) != (BINDING, '1000', '0'):
                raise RuntimeError('incorrect balance or response routing')
        return time.perf_counter_ns() - start

    read(0)
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        start = time.perf_counter()
        pending = [pool.submit(read, i) for i in range(samples)]
        if workload == 'barriers':
            # 读突发期间交替设置、修改和撤销同一订阅，每次从正式 WatchTicks 核对变更结果。
            sub = market.Subscription(client_id=sdk.identity, subscription_id=uid(), revision=1)
            for revision, code in enumerate(('510300.SH', '510500.SH'), 1):
                sub.revision = revision
                sdk.market.SetSubscription(market.SetSubscriptionRequest(
                    subscription=sub, instruments=[{'stock_code': code}]), timeout=sdk.timeout)
                stream = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=sub), timeout=sdk.timeout)
                try:
                    batch = next(stream).batch
                    if not batch.snapshot_complete or [t.instrument.stock_code for t in batch.ticks] != [code]:
                        raise RuntimeError('stale snapshot after subscription change')
                finally:
                    stream.cancel()
            sdk.market.CloseSubscription(sub, timeout=sdk.timeout)
            closed = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=sub), timeout=sdk.timeout)
            try:
                next(closed)
                raise RuntimeError('closed subscription still available')
            except grpc.RpcError as exc:
                if exc.code() != grpc.StatusCode.NOT_FOUND:
                    raise
            finally:
                closed.cancel()
        elapsed = [future.result() for future in pending]
        seconds = time.perf_counter() - start
    return dict(workload=workload, status='OK', requests=len(elapsed), concurrency=concurrency,
                seconds=round(seconds, 3), qps=round(len(elapsed)/seconds, 2), **latency_ms(elapsed))


def ready_report_stream(sdk, lifetime):
    """正式 SHM 握手可能早于回报采集就绪；只在负载开始前等待第一帧心跳。"""
    until = time.monotonic() + sdk.timeout
    request = reports.WatchTradeReportsRequest(binding_id=BINDING, initial=reports.REPLAY_START_EARLIEST_RETAINED)
    while True:
        stream = sdk.reports.WatchTradeReports(request, timeout=lifetime)
        try:
            for frame in stream:
                if frame.HasField('heartbeat'):
                    return stream
            raise RuntimeError('report stream closed during warmup')
        except grpc.RpcError as exc:
            stream.cancel()
            if exc.code() != grpc.StatusCode.UNAVAILABLE or time.monotonic() >= until:
                raise
            time.sleep(.02)


def run_quote_burst(sdk, publish, symbols):
    """一次模拟回调注入 64 轮行情，从 SDK 核对全局源次序并计量到达末条的耗时。"""
    cycles = 64
    symbols = sorted(symbols)
    expected = cycles * len(symbols)
    sub = market.Subscription(client_id=sdk.identity, subscription_id=uid(), revision=1)
    request = market.SetSubscriptionRequest(subscription=sub, instruments=[{'stock_code': c} for c in symbols])
    with ExitStack() as stack:
        sdk.market.SetSubscription(request, timeout=sdk.timeout)
        stack.callback(sdk.market.CloseSubscription, sub, timeout=sdk.timeout)
        stream = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=sub), timeout=max(10, sdk.timeout * 2))
        stack.callback(stream.cancel)
        baseline = next(stream).batch
        base = {tick.instrument.stock_code: (tick.time_ms, tick.volume) for tick in baseline.ticks}
        if not baseline.snapshot_complete or sorted(base) != symbols:
            raise ValueError('quote burst baseline mismatch')
        elapsed = []
        batches = 0
        cursor = baseline.cursor
        start = time.perf_counter_ns()
        publish(cycles)
        for frame in stream:
            arrival = time.perf_counter_ns()
            if frame.HasField('heartbeat'):
                if len(elapsed) == expected:
                    break  # 末尾再等一帧心跳，确保额外或重复的最后一页也会触发失败。
                continue
            batch = frame.batch
            if (batch.kind != market.QUOTE_BATCH_KIND_INCREMENTAL or batch.cursor[:16] != cursor[:16] or
                    int.from_bytes(batch.cursor[16:], 'big') != int.from_bytes(cursor[16:], 'big') + 1):
                raise ValueError('quote burst cursor gap or reset')
            cursor = batch.cursor
            batches += 1
            for tick in batch.ticks:
                iteration, offset = divmod(len(elapsed), len(symbols))
                code = symbols[offset]
                timestamp, volume = base[code]
                if (iteration >= cycles or tick.instrument.stock_code != code or tick.time_ms != timestamp + iteration + 1
                        or tick.volume != volume + (iteration + 1) * 100):
                    raise ValueError('quote burst lost, duplicated or reordered a source tick')
                elapsed.append(arrival - start)
        if len(elapsed) != expected:
            raise RuntimeError('quote burst stream closed early')
    seconds = elapsed[-1] / 1e9
    return dict(workload='quote_burst', status='OK', expected=expected, delivered=len(elapsed), missing=0,
                duplicate_or_out_of_order=0, sdk_batches=batches, seconds=round(seconds, 3),
                ticks_per_second=round(expected / seconds, 2), **latency_ms(elapsed))


def run_stream(sdk, publish, samples, symbols, accounts=False, rate=100):
    """producer 每次生成所订阅证券各一个 Tick；按证券及累计量核对乱序、重复和缺口。"""
    handle = market.Subscription(client_id=sdk.identity, subscription_id=uid(), revision=1)
    request = market.SetSubscriptionRequest(subscription=handle, instruments=[{'stock_code': c} for c in symbols])
    account_request = acct.AccountRequest(binding_id=BINDING)
    deadline = max(sdk.timeout, samples/rate + sdk.timeout*2)
    done = Event()
    publication = []
    account_times = []
    heartbeat_times = []
    errors = []

    def produce():
        schedule = time.perf_counter()
        for _ in range(samples):
            if done.wait(max(0, schedule-time.perf_counter())):
                break
            publication.append(time.perf_counter_ns())
            publish(1)
            schedule += 1/rate

    def query_accounts():
        while not done.is_set():
            start = time.perf_counter_ns()
            result = sdk.accounts.GetAccount(account_request, timeout=sdk.timeout)
            end = time.perf_counter_ns()
            if result.observation.binding_id != BINDING:
                raise ValueError('unexpected account binding')
            account_times.append((start,end))

    def watch_reports(stream):
        for frame in stream:
            if frame.HasField('heartbeat'):
                heartbeat_times.append(time.perf_counter_ns())
            if done.is_set():
                break

    def guard(fn, *args):
        try:
            fn(*args)
        except Exception as exc:
            if not done.is_set():
                errors.append(exc)
                done.set()

    with ExitStack() as stack:
        sdk.market.SetSubscription(request, timeout=sdk.timeout)
        stack.callback(sdk.market.CloseSubscription, handle, timeout=sdk.timeout)
        stream = sdk.market.WatchTicks(market.WatchTicksRequest(subscription=handle), timeout=deadline)
        stack.callback(stream.cancel)
        baseline = next(stream).batch
        previous = {tick.instrument.stock_code:tick.volume for tick in baseline.ticks}
        if not baseline.snapshot_complete or set(previous) != set(symbols):
            raise ValueError('incomplete stream baseline')
        base = previous.copy()
        threads = []

        def start_thread(fn, *args):
            thread = Thread(target=guard, args=(fn, *args))
            threads.append(thread)
            thread.start()

        report_stream = None
        latencies = []
        seen = set()
        duplicate_or_out_of_order = 0
        protobuf_bytes = 0
        expected = samples*len(symbols)
        status = 'OK'
        if accounts:
            report_stream = ready_report_stream(sdk, deadline)
            stack.callback(report_stream.cancel)
        start = time.perf_counter_ns()
        try:
            if accounts:
                start_thread(watch_reports, report_stream)
                start_thread(query_accounts)
            start_thread(produce)
            for frame in stream:
                arrival = time.perf_counter_ns()
                if errors:
                    raise errors[0]
                if frame.HasField('batch'):
                    if frame.batch.kind != market.QUOTE_BATCH_KIND_INCREMENTAL:
                        raise ValueError('unexpected stream reset')
                    protobuf_bytes += frame.ByteSize()
                    for tick in frame.batch.ticks:
                        code = tick.instrument.stock_code
                        sequence, remainder = divmod(tick.volume-base[code],100)
                        if remainder or not 1 <= sequence <= len(publication):
                            raise ValueError('unexpected synthetic tick')
                        identity = (code,sequence)
                        if tick.volume <= previous[code] or identity in seen:
                            duplicate_or_out_of_order += 1
                        previous[code] = tick.volume
                        seen.add(identity)
                        latencies.append(arrival-publication[sequence-1])
                if len(seen) == expected or (not threads[-1].is_alive() and publication and
                                              arrival-publication[-1] >= sdk.timeout*1e9):
                    break
        except grpc.RpcError as exc:
            status = exc.code().name
        finally:
            end = time.perf_counter_ns()
            done.set()
            if report_stream is not None:
                report_stream.cancel()
            for thread in threads:
                thread.join()
        if errors:
            raise errors[0]
    seconds = (end-start)/1e9
    produced = len(publication)*len(symbols)
    result = dict(workload='stream+accounts+reports' if accounts else 'stream', status=status, symbols=len(symbols),
                  target_updates_per_symbol_s=rate, expected=expected, produced=produced, delivered=len(seen),
                  missing=produced-len(seen), duplicate_or_out_of_order=duplicate_or_out_of_order,
                  seconds=round(seconds,3), ticks_per_second=round(len(seen)/seconds,2),
                  protobuf_MB_per_second=round(protobuf_bytes/seconds/1e6,4), **latency_ms(latencies))
    if accounts:
        durations = [b-a for a,b in account_times if b<=end]
        result.update(account_queries=len(durations),account_qps=round(len(durations)/seconds,2),
                      account_latency=latency_ms(durations),report_heartbeats=len(heartbeat_times))
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--samples', type=int, default=500, help='每种快照负载的 RPC 数')
    cli.add_argument('--updates', type=int, default=200, help='每种推送负载每证券更新数')
    cli.add_argument('--symbols', type=int, default=16, help='批量及推送使用的证券数')
    cli.add_argument('--concurrency', type=int, default=4, help='并发快照客户端工作线程数')
    cli.add_argument('--rate', type=float, default=100, help='每只证券每秒目标更新数')
    args = cli.parse_args()
    if min(args.samples,args.updates,args.symbols,args.concurrency) < 1 or not (
            math.isfinite(args.rate) and args.rate > 0) or args.symbols > 100000:
        cli.error('expected positive sizes/rate and valid six-digit symbol range')
    symbols = [f'{500000+n:06d}.SH' for n in range(args.symbols)]
    print(json.dumps(dict(platform=platform.system(),machine=platform.machine(),python=platform.python_version(),
                          transport='in-process JSON envelope', quote_poll_ms=10)),flush=True)
    snapshot_case = MockQmt()
    try:
        snapshot_case.setUp()
        sdk = snapshot_case.readonly_client()
        for codes,parallel in [(symbols[:1],1),(symbols,1),(symbols,args.concurrency)]:
            print(json.dumps(run_unary(sdk,args.samples,parallel,codes)),flush=True)
    finally:
        snapshot_case.doCleanups()

    failed = False
    for mixed in (False,True):
        # 压力导致游标失效时，下一组仍从新的终端、队列和账户库开始。
        fixture = MockQmt()
        try:
            fixture.setUp()
            def publish(count):
                for _ in range(count):
                    fixture.channel.worker.submit(fixture.term.push_tick).result()

            result = run_stream(fixture.readonly_client(),publish,args.updates,symbols,mixed,args.rate)
            print(json.dumps(result),flush=True)
            failed |= (result['status'] != 'OK' or result['delivered'] != result['expected']
                       or bool(result['duplicate_or_out_of_order']))
        finally:
            fixture.doCleanups()
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
